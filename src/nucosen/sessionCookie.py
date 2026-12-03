"""
Copyright 2022 NUCOSen運営会議

This file is part of NUCOSen Broadcast.

NUCOSen Broadcast is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

NUCOSen Broadcast is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with NUCOSen Broadcast.  If not, see <https://www.gnu.org/licenses/>.
"""

from dataclasses import dataclass
from logging import getLogger
from typing import Optional
import json
from pathlib import Path


import httpx
from requests.cookies import RequestsCookieJar
from decouple import AutoConfig
from os import getcwd

class ReLoginRequested(Exception):
    pass


class AuthenticationError(RuntimeError):
    pass


config = AutoConfig(getcwd())
# レビュー3: トランスポート層の全エラーに対応するため httpx.RequestError を指定
NetworkErrors = (httpx.RequestError, httpx.HTTPStatusError, ReLoginRequested)


def get_user_agent() -> str:
    return str(config("NUCOSEN_UA_PREFIX", default="anonymous")) + " / NUCOSen Automatic Login"


UserAgent = get_user_agent()

@dataclass
class Session(object):
    mail_tel: str
    password: str
    mfa_token: str

    user_agent: str = UserAgent
    # レビュー2: requests を使う live.py / quote.py との完全なCookie受け渡し互換性を維持するため、RequestsCookieJar に戻します
    cookie: Optional[RequestsCookieJar] = None

    def login(self):
        getLogger(__name__).error("Cookie以外の旧来のログイン方法（ID/パスワード）は現在無効化されています。")
        raise AuthenticationError("Cloudflare Turnstile対策のため、ID/パスワードでの自動ログインは無効化されています。ブラウザから新しいCookieをエクスポートし、Cookieファイルとして保存して再実行してください。")

    def __mfa_login(self, resp: httpx.Response, header):
        raise AuthenticationError("MFAログインも現在無効化されています。")

    def _auto_save_cookie(self):
        cookie_file = config("NICO_COOKIE_FILE", default="")
        if cookie_file:
            try:
                self.save_cookies(cookie_file)
            except Exception as e:
                getLogger(__name__).warning(f"クッキーの自動保存に失敗しました: {e}")

    def getSessionString(self) -> Optional[str]:
        # NOTE - X-niconico-sessionなどに使用
        if self.cookie is None:
            return None
        fallback_value: Optional[str] = None
        for cookie in self.cookie:
            if cookie.name == "user_session":
                if cookie.domain == ".nicovideo.jp":
                    return cookie.value
                if fallback_value is None:
                    fallback_value = cookie.value
        return fallback_value

    @classmethod
    def from_access_token(cls, access_token: str, mail_tel: str = "", password: str = "", mfa_token: str = "", user_agent: str = UserAgent):
        """Create a Session using an existing `user_session` access token.

        This avoids performing a login with username/password and MFA.
        The provided token is placed into a RequestsCookieJar so existing
        code that relies on `session.cookie` continues to work.
        """
        session = cls(mail_tel, password, mfa_token, user_agent=user_agent)
        jar = RequestsCookieJar()
        jar.set("user_session", access_token, domain=".nicovideo.jp", path="/")
        session.cookie = jar
        getLogger(__name__).info("認証済み情報によるログイン")
        return session

    def save_cookies(self, path: str):
        """Save current cookies to a file as a simple JSON mapping name->value.

        Only saves cookie name and value; this is sufficient for `user_session`.
        """
        if self.cookie is None:
            getLogger(__name__).warning("クッキーが空のため保存できませんでした")
            return
        # レビュー6: dict() によるシンプルでPythonicな辞書変換に変更します
        data = dict(self.cookie)
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        try:
            p.chmod(0o600)
        except OSError:
            pass
        getLogger(__name__).info(f"クッキーを保存しました: {path}")

    @classmethod
    def from_cookie_file(cls, path: str, mail_tel: str = "", password: str = "", mfa_token: str = "", user_agent: str = UserAgent):
        """Create a Session loading cookies from a JSON file saved by `save_cookies`.

        If the file contains name->value mapping, cookies are created with a
        default domain of `.nicovideo.jp` and path `/`.
        """
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(path)
        if p.stat().st_size == 0:
            raise ValueError(f"クッキーファイルが空です: {path}")
        jar = RequestsCookieJar()
        try:
            with p.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"クッキーファイルは辞書形式である必要があります: {path}")
            for name, value in data.items():
                jar.set(name, value, domain=".nicovideo.jp", path="/")
        except json.JSONDecodeError as json_e:
            import http.cookiejar
            try:
                mozilla_jar = http.cookiejar.MozillaCookieJar(path)
                mozilla_jar.load()
                for cookie in mozilla_jar:
                    jar.set_cookie(cookie)
            except Exception as e:
                raise ValueError(f"クッキーファイルの形式が不正です。JSONでもNetscape形式でもありません: {path} (JSON Error: {json_e}, Netscape Error: {e})")
        session = cls(mail_tel, password, mfa_token, user_agent=user_agent)
        session.cookie = jar
        getLogger(__name__).info("認証済み情報によるログイン")
        return session


