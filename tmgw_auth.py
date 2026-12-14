"""玉川大学 学内WiFi 認証スクリプト（0xNOY/tmgw-wifi-authorizer の Python 版）

元のプロジェクト（Rust, Apache-2.0）: https://github.com/0xNOY/tmgw-wifi-authorizer
このファイルは元の処理（認証ページへの POST と応答の判定）を Python で書き直し、
SSID の確認、再試行、通知、誤送信の防止などを加えたもの。

認証情報はユーザー環境変数 TMGW_ID / TMGW_PASSWORD から読み込む。
標準ライブラリだけで動く。ログは残さない。

処理の流れ:
  1. 学内WiFi（SSID が SSID_PATTERN に一致）に接続していなければ、何もせず終了
  2. 他の実行と重ならないようにロックを取る（接続時タスクと定期タスクの同時送信を防ぐ）
  3. 停止中の ID / パスワードなら送らずに終了
  4. 送る前に「未確定の送信回数」を1つ増やして保存する。保存できなければ送らない
  5. 認証ページに ID / パスワードを POST する（認証済みでも「成功」が返る）
     通信エラーのときは RETRY_INTERVAL_SEC 秒おきに最大 RETRY_COUNT 回試す
  6. 結果に応じて状態を更新する
       成功             → 状態ファイルを消す
       パスワード誤り   → すぐ停止
       想定外の応答     → 未確定の回数が MAX_UNCONFIRMED 回に達したら停止
       応答なし（通信エラー）→ サーバーに届いていないので回数を戻す
     送信後に保存できなかった場合も回数は増えたまま残るので、MAX_UNCONFIRMED 回で止まる
  7. --notify のときは結果を Windows の通知で表示する。停止したときは --notify がなくても通知する

状態ファイル（tmgw_state.json）:
  パスワードそのものは保存せず、ID / パスワードの組み合わせのソルト付きハッシュだけを保存する。
  環境変数を別の値に直せば組み合わせが変わるので、自動で再開する。

使い方:
  python tmgw_auth.py           通常の実行（タスクの定期実行用・通知なし）
  python tmgw_auth.py --notify  結果を通知で表示（タスクの接続時実行用）
  python tmgw_auth.py --force   SSID と停止状態の確認を飛ばして必ず認証する（手動テスト用）
  python tmgw_auth.py --reset   停止を解除する（状態ファイルを消すだけで、送信はしない）
"""

import argparse
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import winreg
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

AUTH_URL = "https://dhcp.tamagawa.ac.jp/index.cgi"
SSID_PATTERN = r"^TAMAGAWA"
TIMEOUT_SEC = 6
RETRY_COUNT = 6
RETRY_INTERVAL_SEC = 5
MAX_UNCONFIRMED = 3  # 成功が確定しない送信がこの回数続いたら止める
LOCK_NAME = "Local\\tmgw-wifi-authorizer"
LOCK_WAIT_SEC = 100  # 他の実行の終了を待つ最大秒数（最悪の送信時間 約61秒より長く）
# --notify のとき、終了前にこの秒数だけ待つ。
# 接続時は接続イベントが数秒の間に何件も出るため、その間タスクを実行中にしておき、
# 後続の起動をタスクの「重複起動は無視」設定で捨てさせて、通知の重複を防ぐ。
NOTIFY_HOLD_SEC = 20

STATE_FILE = Path(__file__).with_name("tmgw_state.json")

MSG_SUCCESS = "認証に成功しました。"
MSG_BAD_CREDENTIALS = "ユーザ名かパスワードが間違っています。"
FIX_HINT = "環境変数 TMGW_ID / TMGW_PASSWORD を直すか、確認のうえ --reset で解除してください。"

# PowerShell の AppID を借りてトースト通知を出す（タイトルと本文は環境変数で渡す）
_TOAST_PS = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$x = $t.GetElementsByTagName('text')
$x.Item(0).AppendChild($t.CreateTextNode($env:TMGW_TOAST_TITLE)) > $null
$x.Item(1).AppendChild($t.CreateTextNode($env:TMGW_TOAST_BODY)) > $null
$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show((New-Object Windows.UI.Notifications.ToastNotification $t))
"""


def log(level: str, message: str) -> None:
    # pythonw.exe で起動したときは sys.stdout が None なので、print は何もしない
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} [{level}] {message}")


def notify(title: str, body: str) -> bool:
    """Windows のトースト通知を出す。成功すれば True。"""
    env = dict(os.environ, TMGW_TOAST_TITLE=title, TMGW_TOAST_BODY=body)
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _TOAST_PS],
            env=env,
            capture_output=True,
            timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def get_current_ssid() -> str | None:
    """接続中の WiFi の SSID を返す。未接続なら None。"""
    try:
        out = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout.decode("cp932", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"^\s*SSID\s*:\s*(.+?)\s*$", out, re.MULTILINE)
    return m.group(1) if m else None


def get_user_env(name: str) -> str:
    """ユーザー環境変数を読む。

    タスクスケジューラから起動するとログオン後に設定した値が反映されないことがあるため、
    レジストリ（HKCU\\Environment）を優先して読む。
    """
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            if value:
                return value
    except OSError:
        pass
    return os.environ.get(name, "")


# ---------------------------------------------------------------- ロック

class ProcessLock:
    """Windows の名前付きミューテックスによる、プロセス間の排他ロック。

    持ち主のプロセスが強制終了しても OS が解放するので、ロックが残り続けることはない。
    """

    def __init__(self, name: str):
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32 = k32
        self._handle = k32.CreateMutexW(None, False, name)
        if not self._handle:
            raise OSError(ctypes.get_last_error(), "CreateMutexW failed")
        self._owned = False

    def acquire(self, timeout_sec: float) -> bool:
        r = self._k32.WaitForSingleObject(self._handle, int(timeout_sec * 1000))
        self._owned = r in (0x0, 0x80)  # WAIT_OBJECT_0 / WAIT_ABANDONED（前の持ち主が異常終了）
        return self._owned

    def release(self) -> None:
        if self._owned:
            self._k32.ReleaseMutex(self._handle)
            self._owned = False
        if self._handle:
            self._k32.CloseHandle(self._handle)
            self._handle = None


# ---------------------------------------------------------------- 状態ファイル

def _digest(user: str, password: str, salt: bytes) -> str:
    return hmac.new(salt, f"{user}\0{password}".encode(), hashlib.sha256).hexdigest()


def load_state(user: str, password: str) -> dict:
    """この ID / パスワードの組み合わせの状態を返す。

    ファイルがない・壊れている・別の組み合わせの記録なら、新しい状態を返す。
    """
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if hmac.compare_digest(st["digest"], _digest(user, password, bytes.fromhex(st["salt"]))):
            return {
                "salt": st["salt"],
                "digest": st["digest"],
                "unconfirmed": int(st.get("unconfirmed", 0)),
                "blocked": st.get("blocked") or None,
            }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    salt = secrets.token_bytes(16)
    return {"salt": salt.hex(), "digest": _digest(user, password, salt), "unconfirmed": 0, "blocked": None}


def save_state(st: dict) -> None:
    """状態を保存する。途中で失敗しても壊れたファイルが残らないよう、一時ファイルから置き換える。"""
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def clear_state() -> None:
    STATE_FILE.unlink(missing_ok=True)


# ---------------------------------------------------------------- 認証

# authenticate() の結果
OK, BAD_CREDENTIALS, UNEXPECTED, NO_RESPONSE = "ok", "bad_credentials", "unexpected", "no_response"


def authenticate(ssid: str | None, user: str, password: str) -> tuple[str, str]:
    """認証する。(OK / BAD_CREDENTIALS / UNEXPECTED / NO_RESPONSE, 結果のメッセージ) を返す。"""
    data = urllib.parse.urlencode({"STAT": "1", "USER": user, "PASS": password}).encode()
    last_error = ""
    for attempt in range(1, RETRY_COUNT + 1):
        req = urllib.request.Request(AUTH_URL, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
                body = r.read().decode("euc_jp", errors="replace")  # 応答は EUC-JP
        except urllib.error.HTTPError as e:
            # サーバーから応答はあった（送信は届いている）が、エラー状態だった
            return UNEXPECTED, f"認証ページがエラーを返しました（HTTP {e.code}）。"
        except (urllib.error.URLError, OSError) as e:
            # 接続直後で IP アドレスが未取得などの通信エラー: 少し待って再試行
            last_error = str(e)
            log("WARN", f"[{ssid}] 通信エラー（{attempt}/{RETRY_COUNT} 回目）: {e}")
            if attempt < RETRY_COUNT:
                time.sleep(RETRY_INTERVAL_SEC)
            continue

        if MSG_SUCCESS in body:
            return OK, MSG_SUCCESS
        if MSG_BAD_CREDENTIALS in body:
            return BAD_CREDENTIALS, MSG_BAD_CREDENTIALS
        return UNEXPECTED, "認証ページから想定外の応答がありました。"

    return NO_RESPONSE, f"認証ページに接続できませんでした: {last_error}"


# ---------------------------------------------------------------- 本体

def main() -> int:
    parser = argparse.ArgumentParser(description="玉川大学 学内WiFi 自動認証")
    parser.add_argument("--force", action="store_true", help="SSID と停止状態の確認を飛ばして必ず認証する")
    parser.add_argument("--notify", action="store_true", help="結果を Windows の通知で表示する")
    parser.add_argument("--reset", action="store_true", help="停止を解除する（送信はしない）")
    args = parser.parse_args()

    if args.reset:
        clear_state()
        log("INFO", "停止を解除しました。")
        return 0

    ssid = get_current_ssid()
    if not args.force and (not ssid or not re.search(SSID_PATTERN, ssid)):
        return 0  # 学内WiFiではない（または未接続）: 何もしない

    pending: tuple[str, str, int, bool] | None = None  # ロック解放後に finish() へ渡す (題名, 本文, 終了コード, 必ず通知するか)

    def finish(title: str, message: str, code: int, always_notify: bool = False) -> int:
        log("INFO" if code == 0 else "ERROR", f"[{ssid}] {message}")
        if args.notify or always_notify:
            notify(title, f"{ssid}: {message}")
        if args.notify:
            time.sleep(NOTIFY_HOLD_SEC)
        return code

    user = get_user_env("TMGW_ID")
    password = get_user_env("TMGW_PASSWORD")
    if not user or not password:
        return finish("学内WiFi認証 失敗", "TMGW_ID または TMGW_PASSWORD が設定されていません。", 1)

    lock = ProcessLock(LOCK_NAME)
    try:
        if not lock.acquire(LOCK_WAIT_SEC):
            return 0  # 他の実行がまだ動いている: 今回は何もしない

        # ロックを取ってから状態を読む（待っている間に他の実行が停止を記録したかもしれない）
        st = load_state(user, password)
        # 停止の記録がなくても、成功が確定しない送信が上限に達していれば送らない
        # （送信後に状態を保存できず、停止を記録しそこねた場合の安全策）
        reason = st["blocked"] or (
            f"結果を確定できない送信が{MAX_UNCONFIRMED}回続いた" if st["unconfirmed"] >= MAX_UNCONFIRMED else None
        )
        if reason and not args.force:
            pending = ("学内WiFi認証 停止中", f"自動認証を止めています（理由: {reason}）。{FIX_HINT}", 1, False)
        else:
            # 送る前に回数を増やして保存する。保存できなければ送らない
            st["unconfirmed"] += 1
            try:
                save_state(st)
            except OSError as e:
                pending = ("学内WiFi認証 失敗", f"状態ファイルを保存できないため、送信しませんでした: {e}", 1, False)
            else:
                status, message = authenticate(ssid, user, password)
                try:
                    if status == OK:
                        clear_state()
                        pending = ("学内WiFi認証 成功", message, 0, False)
                    elif status == BAD_CREDENTIALS:
                        st["blocked"] = "パスワード誤り"
                        save_state(st)
                        pending = ("学内WiFi認証 失敗（自動認証を停止）", f"{message} {FIX_HINT}", 1, True)
                    elif status == UNEXPECTED and st["unconfirmed"] >= MAX_UNCONFIRMED:
                        st["blocked"] = f"想定外の応答が{MAX_UNCONFIRMED}回続いた"
                        save_state(st)
                        pending = ("学内WiFi認証 失敗（自動認証を停止）",
                                   f"{message} {MAX_UNCONFIRMED}回続いたため止めます。{FIX_HINT}", 1, True)
                    elif status == UNEXPECTED:
                        pending = ("学内WiFi認証 失敗",
                                   f"{message}（{st['unconfirmed']}/{MAX_UNCONFIRMED} 回目）", 1, False)
                    else:  # NO_RESPONSE: サーバーに届いていないので回数を戻す
                        st["unconfirmed"] -= 1
                        save_state(st)
                        pending = ("学内WiFi認証 失敗", message, 1, False)
                except OSError as e:
                    # 送信後の保存に失敗: 増やした回数は残っているので、MAX_UNCONFIRMED 回で止まる
                    pending = ("学内WiFi認証 失敗", f"{message}（状態ファイルの更新に失敗: {e}）", 1, False)
    finally:
        lock.release()  # 通知と待ち時間の前にロックを放す

    return finish(*pending)


if __name__ == "__main__":
    sys.exit(main())
