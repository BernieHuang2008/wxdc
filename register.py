import json
import os

from config_utils import (
    USERS_DIR,
    WECHAT_CENTER_ID,
    WECHAT_JSESSIONID,
)
from wxdc import AuthInfo, default_priority_for_userno
from wxdc_bind import BindWeChat, UnBindWeChat
import wxapi


def check_account(userno, pwd):
    user_data = {
        "UserNO": userno,
        "pwd": pwd,
        "jsessionid": WECHAT_JSESSIONID,
        "center_id": WECHAT_CENTER_ID,
    }

    try:
        authinfo = AuthInfo()
        authinfo.user_no = userno
        BindWeChat(open_id=authinfo.openid, userno=userno, pwd=pwd)
        authinfo.auth_by_openid()
        authinfo.jsessionid = user_data.get("jsessionid")
        if "center_id" in user_data:
            authinfo.center_id = user_data.get("center_id")

        if not authinfo.token:
            print("Failed to get token during place_order")
            return False, ""

        name = wxapi.get_user_name(authinfo)

        UnBindWeChat(
            userno=authinfo.user_no,
            jsessionid=authinfo.jsessionid,
            x_access_token=authinfo.token,
            center_id=authinfo.center_id,
        )

        return True, name
    except Exception as e:
        print(f"Account validation failed: {e}")
        return False, ""


def login_or_register(userno, pwd):
    """Validate the account with the ordering system, then create/update the user.

    The user is only created (or updated) when the Bind API confirms that the
    student id and password are valid. Otherwise nothing is written.
    """
    ok, name = check_account(userno, pwd)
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
        user_config.setdefault("jsessionid", WECHAT_JSESSIONID)
        user_config.setdefault("priority", default_priority_for_userno(userno))
    else:
        user_config = {
            "UserNO": userno,
            "center_id": WECHAT_CENTER_ID,
            "pwd": pwd,
            "jsessionid": WECHAT_JSESSIONID,
            "spec_conf_date": "",
            "order_date": {},
            "email": "",
            "qfan": False,
            "qfan_slots": [["", "", ""], ["", "", ""]],
            "priority": default_priority_for_userno(userno),
        }

    if name:
        user_config["name"] = name

    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(user_config, f, ensure_ascii=False, indent=4)

    print(f"配置文件已生成: {file_path}")
    return True
