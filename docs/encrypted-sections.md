# Encrypted sections

An encrypted section is a part of a page that opens only with a passphrase. The
browser encrypts it before anything is sent, so the page source, git history,
database, search index, clones, exports and backups hold only ciphertext.

## Use it

In the editor, press **Private section** in the status bar and choose **Anyone
with a passphrase** (editors who do not own the wiki press **Encrypted
section**). Write the text and choose a passphrase of at least 12 characters. The locked section goes in at the
caret. Save the page as usual. Do the same again to edit an existing
section. In the reader, anyone who can open the page can type the passphrase and
press **Unlock**. Text shows headings, lists, bold, code and links; other
Markdown shows as typed.

`<!-- private -->` sections are different: they are stored as readable text and
hidden from everyone but the owner and any accounts named in the marker.

## Limits

- A lost passphrase cannot be recovered.
- Encrypting text that was already saved does not remove it from page history.
- The label, the existence of the section and its approximate length are visible.
- Anyone who can read the page can copy the ciphertext and try passphrases
  offline, so use a long, unusual one.
- WikiHub serves the code that does the encryption. This protects stored data
  and copies of it. It does not protect against someone who controls the server
  and changes that code before you type a passphrase.
- Search, the Ask panel, the Curator and agents see only ciphertext.

## Format v1

A fenced block with the info string `wikihub-encrypted` and one line of JSON:

````
```wikihub-encrypted
{"v":1,"hint":"Budget","iter":600000,"salt":"…","iv":"…","ct":"…"}
```
````

- `salt` (16 bytes), `iv` (12 bytes) and `ct` (ciphertext plus the 16-byte GCM
  tag) are base64url without padding. Salt and IV are random for every save.
- Key: PBKDF2-HMAC-SHA256 over the NFKC-normalized UTF-8 passphrase, `iter`
  rounds (accepted range 100,000 to 5,000,000), 32 bytes.
- Cipher: AES-256-GCM. Additional data is the UTF-8 string
  `wikihub-encrypted:v1:PBKDF2-SHA256:<iter>:A256GCM`.
- `hint` is optional, public and not authenticated.

A block that does not validate renders as an ordinary code block.

## Implementation

`app/static/encrypted-section.html` does all cryptography and is the only place
a passphrase or decrypted text exists. It runs in an iframe sandboxed without
`allow-same-origin`, with a CSP that allows no network access. That keeps the
text away from comments, Ask, analytics and CDN scripts on the page. The reader
gets ciphertext through the URL fragment; `app/static/js/encrypted-section.js`
passes only theme, height and ciphertext. Bump `?v=` in that script and in
`app/renderer.py` when the frame changes.

Regression: `test_encrypted_sections`; browser:
`BASE_URL=http://127.0.0.1:PORT node tests/browser/encrypted_section.mjs`.
