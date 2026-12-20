import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt

# Single source for JWT settings. main.py imports these; do not re-read them there.
SECRET_KEY = os.getenv("SECRET_KEY", "")
ALGORITHM = os.getenv("ALGORITHM", "HS256")
try:
    ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
except ValueError:
    ACCESS_TOKEN_EXPIRE_MINUTES = 30

# OAuth2 scheme with auto_error=False to prevent 401s
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)


# The bearer token when a request carries one, else None; never a 401. Access is
# decided by app/api/middleware/auth_gate.py, not here.
optional_oauth2_scheme = oauth2_scheme


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(
            minutes=ACCESS_TOKEN_EXPIRE_MINUTES
        )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


# Who is asking, for a handler that wants a name: the token's subject, or "test"
# without a valid one. Never raises; access is the auth gate's.
async def get_optional_user(token: Optional[str] = Depends(optional_oauth2_scheme)):
    if token is None:
        return "test"
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return "test"
    return payload.get("sub") or "test"
