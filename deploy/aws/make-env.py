"""Create .env with fresh random secrets. Refuses to overwrite. Prints nothing secret."""
import base64, hashlib, hmac, json, os, secrets, sys, time
if os.path.exists(".env"): sys.exit(".env exists; keeping it")
b = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=").decode()
jwt = secrets.token_hex(32)
def tok(role):
    n = int(time.time())
    m = b(b'{"alg":"HS256","typ":"JWT"}') + "." + b(json.dumps({"role": role, "iss": "nidahai", "iat": n, "exp": n + 10*365*86400}).encode())
    return m + "." + b(hmac.new(jwt.encode(), m.encode(), hashlib.sha256).digest())
os.umask(0o077)
with open(".env", "w") as f:
    for k, v in dict(POSTGRES_PASSWORD=secrets.token_hex(24), DB_API_PASSWORD=secrets.token_hex(24), DB_AUTH_PASSWORD=secrets.token_hex(24),
        JWT_SECRET=jwt, ANON_KEY=tok("anon"), SERVICE_ROLE_KEY=tok("service_role"),
        API_EXTERNAL_URL="https://app.nidahai.com/auth/v1", SITE_URL="https://app.nidahai.com").items(): f.write(f"{k}={v}\n")
print("created .env")
