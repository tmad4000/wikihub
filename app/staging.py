"""Staging-only hosted login. Keep every original WikiHub user in its original scope."""
import hashlib
import os
import re
import secrets
from urllib.parse import urlsplit, parse_qs

from authlib.integrations.flask_client import OAuth
from flask import g, render_template, Blueprint, abort, jsonify, redirect, request, session
from flask_login import current_user, login_user, logout_user
from app import browser_sessions as bindings
from sqlalchemy import text

from app import db
from app.models import User

BASE = "https://wikihub.stg.ideaflow.page:9026"
ISSUER = "https://id.stg.ideaflow.page:9026/api/auth"
READ = {"main.index", "main.explore", "wiki.user_profile", "wiki.wiki_index", "wiki.wiki_page",
        "wiki.sidebar_json", "wiki.wiki_settings", "wiki.wiki_zip", "api.get_account",
        "main.create_wiki_web", "api.get_wiki", "api.list_pages", "api.read_page", "api.search_pages", "api.search_users", "api.list_grants", "api.shared_with_me", "api.wiki_history", "wiki.new_page", "wiki.edit_page", "auth.logout", "static"}
WRITE = {"api.update_wiki": "PATCH", "api.delete_wiki": "DELETE", "api.star_wiki": "POST", "api.unstar_wiki": "DELETE",
         "api.create_wiki": "POST", "api.create_page": "POST", "api.replace_page": "PUT",
         "api.append_section": "POST", "api.revert_page": "POST", "api.share_wiki": "POST", "api.unshare": "DELETE", "api.delete_page": "DELETE", "api.rename_wiki": "POST"}


def install_staging(app):
    app.config["WIKIHUB_STAGE"] = True
    if os.environ.get("WIKIHUB_STORE") != "postgres" or app.config["BASE_URL"] != BASE:
        raise RuntimeError("invalid WikiHub staging backend or origin")
    app.config.update(SESSION_COOKIE_NAME="__Host-wikihub", SESSION_COOKIE_DOMAIN=None)
    bp = Blueprint("wiki_stage", __name__)
    remote = OAuth(app).register("ideaflow", client_id=os.environ["IDEAFLOW_CLIENT_ID"],
        client_secret=os.environ["IDEAFLOW_CLIENT_SECRET"], server_metadata_url=ISSUER+"/.well-known/openid-configuration",
        client_kwargs={"scope":"openid email profile","code_challenge_method":"S256"})
    @bp.get("/auth/ideaflow")
    def login():
        prompt="select_account" if request.args.get("switch")=="1" else "none" if request.args.get("silent")=="1" else None
        response=remote.authorize_redirect(BASE+"/auth/ideaflow/callback",**({"prompt":prompt} if prompt else {}))
        if prompt=="none":
            session["wiki_silent_state"]=parse_qs(urlsplit(response.location).query)["state"][0]
        else:
            session.pop("wiki_silent_state",None)
        return response

    @bp.get("/auth/ideaflow/callback")
    def callback():
        silent=session.pop("wiki_silent_state",None)
        state=request.args.get("state","")
        if silent and secrets.compare_digest(silent,state) and request.args.get("error") in ("login_required","interaction_required","consent_required","account_selection_required"):
            remote.framework.clear_state_data(session,state)
            return redirect(BASE+"/?signin=guest")
        token = remote.authorize_access_token()
        claims = token.get("userinfo") or {}
        subject = claims.get("sub")
        if claims.get("iss") != ISSUER or not isinstance(subject, str) or not subject:
            abort(403)
        profile = remote.userinfo(token=token)
        if profile.get("sub") != subject or profile.get("email_verified") is not True or profile.get("email") not in (
                "reader@staging.invalid", "editor@staging.invalid",
                "alice@staging.invalid", "bob@staging.invalid"):
            abort(403)
        params = {"issuer":ISSUER, "sub":subject}
        uid = db.session.execute(text("SELECT user_id FROM staging_members WHERE issuer=:issuer AND subject=:sub"),params).scalar()
        if uid is None:
            name = "stage-"+hashlib.sha256((ISSUER+"\0"+subject).encode()).hexdigest()[:24]
            user = User(username=name, display_name="Staging wiki owner")
            db.session.add(user)
            db.session.flush()
            db.session.execute(text("INSERT INTO staging_members VALUES (:issuer,:sub,:uid)"),{**params,"uid":user.id})
            db.session.commit()
        else:
            user = db.session.get(User,uid)
        key=bindings.bind(user,token,profile.get("name"))
        if not key and os.environ.get("IDEAFLOW_REQUIRE_SESSION_STATUS")=="1":
            abort(503)
        bindings.forget(session.get("wiki_browser_key"))
        session.clear()
        if key:
            session["wiki_browser_key"]=key
        login_user(user)
        return redirect(BASE+"/")

    @bp.get("/auth/staging-account")
    def account():
        return jsonify(username=current_user.username if current_user.is_authenticated else None,
                       name=(getattr(g,"wiki_binding",None) or {}).get("name"),
                       logoutMarker=bindings.marker(session["wiki_browser_key"]) if getattr(g,"wiki_binding",None) else None)

    @bp.get("/health/staging")
    def health():
        return jsonify(store="postgres", staging=True)

    @bp.post("/auth/ideaflow/logout")
    def logout():
        if request.headers.get("Origin")!=BASE:
            abort(403)
        key=session.get("wiki_browser_key")
        local=request.form.get("scope")=="local"
        if key:
            if not secrets.compare_digest(request.form.get("session",""),bindings.marker(key)):
                abort(409)
            binding=bindings.read(key,current_user)
            if binding and not local:
                bindings.end(remote.load_server_metadata().get("end_session_endpoint"),ISSUER,remote.client_id,binding)
            bindings.forget(key)
        session.clear()
        logout_user()
        if local:
            session["wiki_local_logout"]=True
        return redirect(BASE+"/?signin=guest",303)

    @bp.get("/logout")
    def logout_alias():
        return render_template("wiki_logout.html") if current_user.is_authenticated else redirect(BASE+"/?signin=guest")

    @app.context_processor
    def account_view():
        key=session.get("wiki_browser_key")
        return {"wiki_issuer_menu":True,"wiki_logout_marker":bindings.marker(key) if key else ""}

    app.register_blueprint(bp)
    @app.after_request
    def protect_search_cache(response):
        if request.endpoint in ("main.create_wiki_web","api.get_account","api.get_wiki","wiki.sidebar_json","wiki.wiki_settings","wiki.wiki_zip","api.search_pages","api.wiki_history","api.list_grants","api.shared_with_me","wiki.edit_page","wiki.new_page"):
            response.headers["Cache-Control"] = "private, no-store"
            response.vary.add("Cookie")
            response.vary.add("Authorization")
        return response

    @app.before_request
    def allow_staged_routes():
        endpoint=request.endpoint or ""
        if current_user.is_authenticated and endpoint not in ("static","wiki_stage.login","wiki_stage.callback","wiki_stage.health"):
            key=session.get("wiki_browser_key")
            g.wiki_binding=bindings.read(key,current_user)
            if (key and (not g.wiki_binding or not bindings.active(ISSUER,remote.client_id,g.wiki_binding["receipt"]))) or (not key and os.environ.get("IDEAFLOW_REQUIRE_SESSION_STATUS")=="1"):
                # This request may be in a read-only wiki checkout. The inactive receipt already denies identity.
                session.clear()
                logout_user()
                g.wiki_binding=None
        if endpoint=="auth.logout":
            return logout_alias()
        if endpoint in ("main.index","main.explore") and request.method=="GET" and request.headers.get("Sec-Fetch-Dest")=="document" and not current_user.is_authenticated and os.environ.get("IDEAFLOW_AUTO_SIGNIN")=="1" and not session.get("wiki_local_logout") and request.args.get("signin")!="guest":
            return redirect(BASE+"/auth/ideaflow?silent=1")
        if endpoint=="auth.login" or request.path=="/login":
            return redirect(BASE+"/auth/ideaflow")
        if endpoint.startswith("wiki_stage.") or (endpoint in READ and request.method in ("GET","HEAD")):
            return None
        if endpoint == "main.create_wiki_web" and request.method == "POST":
            if request.headers.get("Origin") != BASE:
                abort(403)
            if request.mimetype not in ("application/x-www-form-urlencoded", "multipart/form-data"):
                abort(415)
            return None
        if WRITE.get(endpoint) == request.method:
            if request.headers.get("Origin") != BASE or not request.is_json:
                abort(403)
            if endpoint == "api.update_wiki":
                data = request.get_json(silent=True)
                if not isinstance(data, dict) or not data or set(data) - {"title", "description"}:
                    return jsonify(error="Only title and description are editable on this staging origin"), 400
                if any(value is not None and not isinstance(value, str) for value in data.values()):
                    return jsonify(error="Invalid wiki metadata"), 400
            if endpoint in ("api.share_wiki", "api.unshare"):
                data = request.get_json(silent=True)
                if not isinstance(data, dict) or not isinstance(data.get("username"), str) or not data["username"] or data.get("email"):
                    return jsonify(error="Choose a staging account by username"), 400
                pattern = data.get("pattern", "")
                if not isinstance(pattern, str) or not re.fullmatch(r"(?:\*|[\w.-]+(?:/[\w.-]+)*(?:/\*)?)", pattern) or any(x in (".", "..", ".wikihub") for x in pattern.split("/")):
                    return jsonify(error="Invalid share scope"), 400
            return None
        return jsonify(error="unavailable on the staging backend"),503
