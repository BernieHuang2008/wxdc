import json
import os
import time

from config_utils import (
    USERS_DIR,
    WECHAT_CENTER_ID,
)
from wxdc import AuthInfo, default_priority_for_userno
from wxdc_bind import BindWeChat, UnBindWeChat
import wxapi


def check_account(userno, pwd):
    user_data = {
        "UserNO": userno,
        "pwd": pwd,
        "center_id": WECHAT_CENTER_ID,
    }

    try:
        authinfo = AuthInfo()
        authinfo.user_no = userno
        BindWeChat(
            open_id=authinfo.openid,
            userno=userno,
            pwd=pwd,
            jsessionid=authinfo.jsessionid,
        )
        authinfo.auth_by_openid()
        if "center_id" in user_data:
            authinfo.center_id = user_data.get("center_id")

        if not authinfo.token:
            print("Failed to get token during place_order")
            return False, "", ""

        name = wxapi.get_user_name(authinfo)
        emp_id = str(authinfo.emp_id or "").strip()

        UnBindWeChat(
            userno=authinfo.user_no,
            jsessionid=authinfo.jsessionid,
            x_access_token=authinfo.token,
            center_id=authinfo.center_id,
        )

        return True, name, emp_id
    except Exception as e:
        print(f"Account validation failed: {e}")
        return False, "", ""


NAME_FETCH_RETRY_SECONDS = 6 * 60 * 60


def ensure_user_name(user_data, user_file):
    """Best-effort fetch and persist the real name and emp id for an account.

    Existing sessions keep a long-lived cookie, so they never hit the login
    path again. This lets the homepage fill in the name without forcing a
    re-login, while throttling retries when the lookup fails.
    """
    if not isinstance(user_data, dict):
        return user_data
    if user_data.get("name") and user_data.get("emp_id"):
        return user_data
    if not user_data.get("pwd"):
        return user_data

    now = time.time()
    try:
        last = float(user_data.get("name_fetch_at") or 0)
    except (TypeError, ValueError):
        last = 0
    if now - last < NAME_FETCH_RETRY_SECONDS:
        return user_data

    user_data["name_fetch_at"] = int(now)
    ok, name, emp_id = check_account(user_data.get("UserNO"), user_data.get("pwd"))
    if ok and name:
        user_data["name"] = name
    if ok and emp_id:
        user_data["emp_id"] = emp_id
    try:
        with open(user_file, "w", encoding="utf-8") as f:
            json.dump(user_data, f, ensure_ascii=False, indent=4)
    except OSError:
        pass
    return user_data


def login_or_register(userno, pwd):
    """Validate the account with the ordering system, then create/update the user.

    The user is only created (or updated) when the Bind API confirms that the
    student id and password are valid. Otherwise nothing is written.
    """
    ok, name, emp_id = check_account(userno, pwd)
    if not ok:
        return False

    os.makedirs(USERS_DIR, exist_ok=True)
    file_path = os.path.join(USERS_DIR, f"{userno}.json")

    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                user_config = json.load(f)
        except (OSError, json.JSONDecodeError):
            user_config = {}
        user_config["UserNO"] = userno
        user_config["pwd"] = pwd
        user_config.setdefault("center_id", WECHAT_CENTER_ID)
        user_config.setdefault("priority", default_priority_for_userno(userno))
        user_config.pop("jsessionid", None)
    else:
        user_config = {
            "UserNO": userno,
            "center_id": WECHAT_CENTER_ID,
            "pwd": pwd,
            "spec_conf_date": "",
            "order_date": {},
            "email": "",
            "qfan": False,
            "qfan_slots": [["", "", ""], ["", "", ""]],
            "priority": default_priority_for_userno(userno),
        }

    if name:
        user_config["name"] = name
    if emp_id:
        user_config["emp_id"] = emp_id

    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(user_config, f, ensure_ascii=False, indent=4)

    print(f"配置文件已生成: {file_path}")
    return True
