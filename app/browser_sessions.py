"""Browser-only bindings for the hosted Ideaflow login."""
import base64
import hashlib
import json
import re
import secrets
from urllib.parse import urlsplit

import requests
from cryptography.fernet import Fernet
from flask import abort
from sqlalchemy import text

from app import db

def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()

def marker(key):
    return digest('WikiHub logout:'+key)

def cipher(key):
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(('WikiHub binding:'+key).encode()).digest()))

def bind(user, token, name):
    receipt=token.get('ideaflow_session_receipt')
    if not isinstance(receipt,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{43}',receipt):
        return None
    key=secrets.token_urlsafe(32)
    value=cipher(key).encrypt(json.dumps({'receipt':receipt,'hint':token['id_token'],'name':name}).encode()).decode()
    db.session.execute(text("INSERT INTO wiki_browser_sessions(key_hash,user_id,binding,expires_at) VALUES(:key,:uid,:blob,now()+interval '7 days')"),{'key':digest(key),'uid':user.id,'blob':value})
    db.session.commit()
    return key

def read(key, user):
    if not key or not user.is_authenticated:
        return None
    value=db.session.execute(text("SELECT binding FROM wiki_browser_sessions WHERE key_hash=:key AND user_id=:uid AND expires_at>now()"),{'key':digest(key),'uid':user.id}).scalar()
    return json.loads(cipher(key).decrypt(value.encode())) if value else None

def forget(key):
    if key:
        db.session.execute(text('DELETE FROM wiki_browser_sessions WHERE key_hash=:key'),{'key':digest(key)})
        db.session.commit()

def active(issuer,client,receipt):
    try:
        response=requests.post(issuer+'/oauth2/session-status',json={'client_id':client,'receipt':receipt},allow_redirects=False,timeout=4)
        response.raise_for_status()
        value=response.json().get('active')
    except (ValueError,requests.RequestException):
        abort(503)
    if not isinstance(value,bool):
        abort(503)
    return value

def end(endpoint,issuer,client,binding):
    if not endpoint or urlsplit(endpoint).netloc!=urlsplit(issuer).netloc or urlsplit(endpoint).scheme!='https':
        abort(503)
    try:
        response=requests.get(endpoint,params={'client_id':client,'id_token_hint':binding['hint']},allow_redirects=False,timeout=5)
    except requests.RequestException:
        abort(502)
    if not 200<=response.status_code<300 or active(issuer,client,binding['receipt']):
        abort(502)
