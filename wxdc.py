import requests
import logging
import argparse
import json
import os
import random
import string
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from wxdc_bind import BindWeChat, UnBindWeChat, generate_jsessionid
import time
from datetime import date, datetime, timedelta
from config_utils import (
    LLM_API_KEY,
    LLM_ENDPOINT,
    LLM_MODEL,
    MENUS_DIR,
    PENDING_ORDERS_DIR,
    QFAN_HISTORY_FILE,
    QFAN_TIME_FILE,
    USERS_DIR,
    WEB_BASE_URL,
)
from email_utils import send_email
import wxutils
import genorder_img, genorder_html
import menu_store
import order_service
import qfan_status
import wxapi

def ask_llm(prompt: str) -> str:
    # Use Pollinations AI API for LLM interaction
    url = LLM_ENDPOINT
    api_key = LLM_API_KEY
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "user", "content": prompt}
        ],
        "response_format": {
            'type': 'json_object'
        }
    }
    try:
        response = requests.post(url, json=payload, headers=headers)
        response.raise_for_status()
        return response.json().get("choices")[0].get("message")
    except requests.exceptions.RequestException as e:
        logging.error(f"Failed to call LLM: {e}")
        return ""

def generate_openid(length=30):
    """Return a random openid made of [0-9a-zA-Z]."""
    alphabet = string.digits + string.ascii_lowercase + string.ascii_uppercase
    return "".join(random.choice(alphabet) for _ in range(length))


class AuthInfo:
    center_id = "9053"  # szsy gzb
    user_no = None
    token = None
    jsessionid = None
    emp_id = None
    emp_type = None

    def __init__(self, openid=None):
        # Every auth session gets its own random openid and JSESSIONID to avoid
        # collisions between concurrent runs / accounts.
        self._openid = openid or generate_openid()
        self.center_id = "9053"
        self.user_no = None
        self.token = None
        self.jsessionid = generate_jsessionid()
        self.emp_id = None
        self.emp_type = None

    @property
    def openid(self):
        return self._openid

    def auth_by_openid(self, openid=None):
        self._openid = openid or self._openid or generate_openid()

        url = "http://wxdc.szsy.cn/api/wechat/oauth"
        params = {
            "openId": self._openid
        }
        headers = {
            "Host": "wxdc.szsy.cn",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Linux; Android 12; LIO-AN00 Build/HUAWEILIO-AN00; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/142.0.7444.173 Mobile Safari/537.36 XWEB/1420153 MMWEBSDK/20251101 MMWEBID/2946 MicroMessenger/8.0.67.3000(0x28004351) WeChat/arm64 Weixin NetType/WIFI Language/zh_CN ABI/arm64",
            "Accept": "application/json, text/plain, */*"
        }
        
        try:
            response = requests.post(url, params=params, headers=headers)
            response.raise_for_status()
            
            auth_data = response.json()
            result = auth_data.get("result") or {}
            self.center_id = str(result.get("centerId"))
            self.token = result.get("token")
            self.emp_id = result.get("empId")
            self.emp_type = result.get("empType")
            print(auth_data)
           # self.jsessionid = auth_data.get("result").get("jsessionid")
            
            logging.info("Authentication successful")
            
        except requests.exceptions.RequestException as e:
            logging.error(f"Authentication failed: {e}")
        except ValueError as e:
            logging.error(f"Error parsing auth response: {e}")

    def reauth(self):
        logging.info("Re-authenticating...")
        self.auth_by_openid(self._openid)

    def isCompleted(self):
        # print([self.user_no, self.token, self.jsessionid])
        return all([self.user_no, self.token, self.jsessionid])

class CanteenMenu:
    authinfo = None

    _menu = None

    def __init__(self, date=None, auth=None):
        self.date = date
        self.authinfo = auth

    def isCompleted(self):
        return self.authinfo.isCompleted()
    
    @property
    def menu(self):
        if self._menu is None:
            self.fetch_menu()
        return self._menu

    def fetch_menu(self):
        if not self.isCompleted():
            raise ValueError("User information is incomplete.")
        
        url = "http://wxdc.szsy.cn/api/orderdata/getOrderFoodList"
        params = {
            "selectdate": self.date,
            "userno": self.authinfo.user_no,
            "foodtype": ""
        }
        headers = {
            "Host": "wxdc.szsy.cn",
            "Proxy-Connection": "keep-alive",
            "Content-Length": "0",  # Explicitly setting content-length to 0 as per the raw request, though requests usually handles this
            "X-Access-Token": self.authinfo.token,
            "CENTER_ID": self.authinfo.center_id,
            "User-Agent": "Mozilla/5.0 (Linux; Android 12; LIO-AN00 Build/HUAWEILIO-AN00; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/142.0.7444.173 Mobile Safari/537.36 XWEB/1420153 MMWEBSDK/20251101 MMWEBID/2946 MicroMessenger/8.0.67.3000(0x28004351) WeChat/arm64 Weixin NetType/WIFI Language/zh_CN ABI/arm64",
            "Accept": "application/json, text/plain, */*",
            "Origin": "http://wxdc.szsy.cn",
            "X-Requested-With": "com.tencent.mm",
            "Referer": "http://wxdc.szsy.cn/order/orderFood",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "zh-CN,zh;q=0.9,en-CN;q=0.8,en-US;q=0.7,en;q=0.6",
            "Cookie": f"JSESSIONID={self.authinfo.jsessionid}"
        }

        tolerance = 3
        while tolerance > 0:
            tolerance -= 1

            response = requests.post(url, params=params, headers=headers)

            match response.status_code:
                case 200:
                    pass
                case 401:
                    # Unauthorized access
                    self.authinfo.reauth()
                    continue
                case _:
                    logging.info("Status Code:", str(response.status_code))
                    logging.info("Response Headers:", str(response.headers))
                    continue
            
            # Try to parse JSON if possible
            try:
                self._menu = response.json().get("result")
                # logging.info("Response JSON:", self._menu)
                tolerance = 1000
                break
            except ValueError:
                logging.error("Error Decoding JSON: ", response.text)
                # logging.info("Response Text:", response.text)

        if tolerance == 0:
            logging.error("Failed to fetch menu after multiple attempts.")


class AutoOrder:
    authinfo = None
    requirement = None

    def __init__(self):
        # Per-instance maps: these must NOT be shared between AutoOrder
        # instances (e.g. different users in the same process), otherwise the
        # fake_id_counter of a new instance restarts at 0 while the reverse
        # map still holds the previous instance's ids, causing fake ids to be
        # translated back to the wrong real dish.
        self.id_map = {
            # real_id: fake_id
        }
        self.id_map_reverse = {}
        self.fake_id_counter = 0

    def realid_2_fakeid(self, real_id):
        if real_id not in self.id_map:
            fake_id = self.fake_id_counter
            self.id_map[real_id] = fake_id
            self.id_map_reverse[fake_id] = real_id
            self.fake_id_counter += 1

        return self.id_map[real_id]

    def fakeid_2_realid(self, fake_id):
        return self.id_map_reverse[int(fake_id)]

    def organize_menu(self, foodlist):
        new_foodlist = []

        if not foodlist:
            return new_foodlist

        for food in foodlist:
            # sold out
            if food.get("ydflag"):
                continue

            new_food = {
                "id": self.realid_2_fakeid(food.get("id")),
                "name": food.get("name"),
                "price": float(food.get("price")),
            }
            new_foodlist.append(new_food)

        return new_foodlist
    
    def build_prompt_menus(self, weekly_data):
        prompt_menus = {}
        for day_key, day_info in weekly_data.items():
            date_str = day_info["date"]
            menu_info = day_info.get("menu", {})
            prompt_menus[date_str] = {}
            for meal in ["breakfastorders", "lunchorders", "supperorders"]:
                if menu_info and meal in menu_info and menu_info[meal]:
                    prompt_menus[date_str][meal] = self.organize_menu(menu_info[meal])
                else:
                    prompt_menus[date_str][meal] = []
        return prompt_menus

    def build_prompt(self, weekly_data):
        """Assemble the full ordering prompt for ``weekly_data`` without calling the LLM."""
        prompt_menus = self.build_prompt_menus(weekly_data)
        return f"""
        你是一个食堂自动订餐系统，需要根据用户的需求以及一周的菜单，一次性为一周完成订餐。订餐结果请返回JSON格式。以日期为键，值为各餐的订餐列表（内容包括：所定餐品的id, name, price）。
        例如：
        # EXAMPLE JSON OUTPUT
        {{
            "2024-03-25": {{
                "breakfastorders": [{{
                    "id": "12345abc",
                    "name": "肉包子",
                    "price": 2.5
                }}],
                "lunchorders": [...],
                "supperorders": [...]
            }},
            "2024-03-26": {{ ... }}
        }}
        其中：
        - 字典的第一级键是日期。如果是休息日没有安排餐饮，可以为空json或者省略。
        - 只能订购提供的菜单中有的餐品（对应日期对应餐次的菜单）。如果没有提供对应的菜单（比如菜单为空），请返回空列表 []，或者不要包含该餐次。
        - 所有信息必须与菜单上的信息完全一致，才能订餐成功。请谨慎对待！
        - 如果某餐的菜单为空，不能订餐。

        请在思考时double check你的订餐结果是否满足要求，是否有不合理的地方（比如订了一个菜，但是这个菜在当天的菜单里没有）。如果发现问题，请修改你的订餐结果，直到它完全满足要求为止。

        # Order Requirement:
        {self.requirement}

        # Weekly Canteen Menu:
        {json.dumps(prompt_menus, ensure_ascii=False)}
        """, prompt_menus

    def auto_order_week(self, weekly_data):
        prompt, prompt_menus = self.build_prompt(weekly_data)

        logging.info("Prompt to LLM: %s", prompt)

        res = ask_llm(prompt)

        logging.info("LLM Response: %s", res)
        
        weekly_orders = json.loads(res.get("content"))

        # verify and populate
        for day_key, day_info in weekly_data.items():
            date_str = day_info["date"]
            day_info["auto_order"] = {
                "breakfastorders": [],
                "lunchorders": [],
                "supperorders": []
            }
            if date_str in weekly_orders:
                for meal in ["breakfastorders", "lunchorders", "supperorders"]:
                    CAIs = weekly_orders[date_str].get(meal, [])
                    # check
                    valid_orders = []
                    org_menu = prompt_menus.get(date_str, {}).get(meal, [])
                    for cai in CAIs:
                        if any(food['id'] == cai['id'] and food['name'] == cai['name'] and food['price'] == cai['price'] for food in org_menu):
                            valid_orders.append({
                                "id": self.fakeid_2_realid(cai['id']),
                                "name": cai['name'],
                                "price": cai['price']
                            })
                        else:
                            logging.error(f"Ordered item not found in menu for {date_str} {meal}: {cai}")
                    day_info["auto_order"][meal] = valid_orders

        return True


def gather_week_menus_for_prompt(user_data, target_monday=None):
    """Collect a full week of menus (keyed by date) for a user.

    The stored shared menu for the target week is used when available so that
    a debug run usually does not need to touch the school system at all.
    """
    if target_monday is None:
        target_monday = date.today() + timedelta(days=(7 - date.today().weekday()))
    week_key = target_monday.isoformat()

    week_day_menus = menu_store.load_week_menus(week_key)
    if not week_day_menus:
        user_no = user_data.get("UserNO")
        authinfo = AuthInfo()
        authinfo.user_no = user_no
        try:
            BindWeChat(
                open_id=authinfo.openid,
                userno=user_no,
                pwd=user_data.get("pwd"),
                jsessionid=authinfo.jsessionid,
            )
            authinfo.auth_by_openid()
            if not authinfo.token:
                raise RuntimeError("Authentication failed: empty token")
            for offset in range(7):
                menu_date = target_monday + timedelta(days=offset)
                canteen_menu = get_canteen_menu(menu_date.isoformat(), authinfo)
                menu = canteen_menu.menu or {}
                week_day_menus[menu_date.isoformat()] = {
                    "breakfastorders": menu.get("breakfastorders", []),
                    "lunchorders": menu.get("lunchorders", []),
                    "supperorders": menu.get("supperorders", []),
                }
        finally:
            try:
                UnBindWeChat(
                    userno=authinfo.user_no,
                    jsessionid=authinfo.jsessionid,
                    x_access_token=authinfo.token,
                    center_id=authinfo.center_id,
                )
            except Exception:
                logging.exception("Failed to unbind WeChat after debug menu fetch")

    weekly_data = {}
    for offset in range(7):
        menu_date = target_monday + timedelta(days=offset)
        day_menu = week_day_menus.get(menu_date.isoformat(), {}) or {}
        weekly_data[str(offset + 1)] = {
            "date": menu_date.isoformat(),
            "menu": {
                "breakfastorders": day_menu.get("breakfastorders", []),
                "lunchorders": day_menu.get("lunchorders", []),
                "supperorders": day_menu.get("supperorders", []),
            },
        }
    return weekly_data


def build_debug_prompt(user_data, requirement=None):
    """Build the auto-ordering prompt without calling any LLM.

    This lets the browser hand the exact prompt off to DeepSeek using the
    user's own web account instead of the server's API token.
    """
    weekly_data = gather_week_menus_for_prompt(user_data)
    auto_order = AutoOrder()
    auto_order.requirement = requirement if requirement is not None else user_data.get("req", "")
    return auto_order.build_prompt(weekly_data)[0]


canteen_menu_lazy_fetch_cache = {}
def get_canteen_menu(date, authinfo):
    cache_key = date
    if cache_key in canteen_menu_lazy_fetch_cache:
        return canteen_menu_lazy_fetch_cache[cache_key]

    canteen_menu = CanteenMenu(date, auth=authinfo)
    canteen_menu.fetch_menu()
    canteen_menu_lazy_fetch_cache[cache_key] = canteen_menu
    return canteen_menu


def run_one(user_file, week="current"):
    """Generate orders for one user.

    ``week='current'`` targets the coming Monday (Friday run) and uses
    order_date keys 1-7.  ``week='next'`` targets the Monday after that
    (Sunday advance run) and uses order_date keys 8-14.
    """
    with open(user_file, "r", encoding="utf-8") as f:
        user_data = json.load(f)

    user_no = user_data.get("UserNO")
    logging.info(f"Processing orders for user: {user_no} (week={week})")

    authinfo = AuthInfo()
    authinfo.user_no = user_no
    try:
        BindWeChat(
            open_id=authinfo.openid,
            userno=user_data.get("UserNO"),
            pwd=user_data.get("pwd"),
            jsessionid=authinfo.jsessionid,
        )
    except Exception as e:
        logging.exception("Failed to bind WeChat.")
        return

    authinfo.auth_by_openid()

    next_monday = date.today() + timedelta(days=(7 - date.today().weekday()))
    week_offset = 7 if week == "next" else 0
    target_monday = next_monday + timedelta(days=week_offset)

    data = {}

    auto_order = AutoOrder()
    auto_order.authinfo = authinfo
    auto_order.requirement = user_data.get("req", "")

    # Fetch the whole target week once so the shared menu file is complete
    # even when a particular user only orders a few days.
    week_day_menus = {}
    for offset in range(7):
        menu_date = target_monday + timedelta(days=offset)
        canteen_menu = get_canteen_menu(menu_date.isoformat(), authinfo)
        menu = canteen_menu.menu or {}
        week_day_menus[menu_date.isoformat()] = {
            "breakfastorders": menu.get("breakfastorders", []),
            "lunchorders": menu.get("lunchorders", []),
            "supperorders": menu.get("supperorders", []),
        }

    configured_dates = user_data.get("order_date", {}) or {}
    for source_day in range(1, 8):
        dayorder = configured_dates.get(str(source_day + week_offset), "")
        if not dayorder:
            continue

        order_date = target_monday + timedelta(days=source_day - 1)
        full_menu = week_day_menus.get(order_date.isoformat(), {})

        data[str(source_day)] = {
            "date": order_date.isoformat(),
            "menu": {
                "breakfastorders": full_menu.get("breakfastorders", []) if "b" in dayorder else [],
                "lunchorders": full_menu.get("lunchorders", []) if "l" in dayorder else [],
                "supperorders": full_menu.get("supperorders", []) if "s" in dayorder else [],
            },
        }

    # read special config date from user data
    spec_conf_raw = user_data.get("spec_conf_date", "")
    if spec_conf_raw:
        spec_conf = spec_conf_raw.strip().split("\n")
        for line in spec_conf:
            line = line.strip()
            if not line:
                continue
            spec_date, submenus = line.split(" ", 1)
            submenus = submenus.split(" ")

            try:
                spec_date_obj = date.fromisoformat(spec_date)
            except ValueError:
                logging.warning(f"Invalid special date: {spec_date}")
                continue

            if target_monday <= spec_date_obj < target_monday + timedelta(days=7):
                day_offset = (spec_date_obj - target_monday).days

                canteen_menu = CanteenMenu(spec_date, auth=authinfo)

                if str(day_offset + 1) in data:
                    current_menu = data[str(day_offset + 1)]["menu"]
                else:
                    current_menu = {
                        "breakfastorders": [],
                        "lunchorders": [],
                        "supperorders": [],
                    }

                full_special_menu = week_day_menus.setdefault(
                    spec_date,
                    {
                        "breakfastorders": [],
                        "lunchorders": [],
                        "supperorders": [],
                    },
                )
                if canteen_menu.menu:
                    for meal_key in ("breakfastorders", "lunchorders", "supperorders"):
                        if meal_key in canteen_menu.menu:
                            full_special_menu[meal_key] = canteen_menu.menu[meal_key]

                for submenu in submenus:
                    meal = f"{submenu}orders"
                    if canteen_menu.menu and meal in canteen_menu.menu:
                        current_menu[meal] = canteen_menu.menu[meal]

                data[str(day_offset + 1)] = {
                    "date": spec_date,
                    "menu": current_menu,
                }

    # unbind after all menu fetching is done
    UnBindWeChat(userno=user_no, jsessionid=authinfo.jsessionid, x_access_token=authinfo.token, center_id=authinfo.center_id)

    # Call AI to process whole week orders at once
    auto_order.auto_order_week(data)

    # Store the shared full-week menu once; pending orders only keep a reference.
    menu_store.save_week_menus(target_monday.isoformat(), week_day_menus)
    for day_info in data.values():
        if isinstance(day_info, dict):
            day_info["menu_ref"] = target_monday.isoformat()
            day_info.pop("menu", None)

    output_filename = f"order_{user_no}_{target_monday.isoformat()}.json"
    PENDING_ORDERS_DIR.mkdir(parents=True, exist_ok=True)
    output_path = PENDING_ORDERS_DIR / output_filename
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)

    # Inform User
    for inform_via in user_data.get("inform_via", []):
        match inform_via:
            case "email":
                html_body = genorder_html.generate_html_table(data, user_no, target_monday, output_filename)
                user_email = user_data.get("email", "berniehuang2008@163.com")
                send_email(f"自动订餐系统 - {user_no}", html_body, user_email)
            case "wechat":
                try:
                    logging.info("Wechat ADB Operation Started")
                    wxutils.connect()

                    for _ in range(2):
                        res = wxutils.navigate_to_chat(*user_data.get("wechat"))
                        if res == True:
                            break
                        else:
                            logging.error(f"WeChat navigation failed ({_}): {res}.")
                            wxutils.back_to_home()

                    wxutils.send_text(f"自动订餐系统 （{datetime.now().strftime('%H:%M:%S')}） - {user_no}")
                    genorder_img.generate_order_summary_image(data, user_no, target_monday)
                    wxutils.send_image("/app/order_summary.png")
                    time.sleep(0.5)
                    wxutils.send_text(f"快捷操作\n\n> 快速提交：{WEB_BASE_URL}/submit_order_from_email/{output_filename}\n\n> 编辑订单：{WEB_BASE_URL}/pending_orders/{output_filename}")
                    wxutils.navigate_to_tongxunlu_from_chat()
                    logging.info("WeChat notification sent successfully.")
                except:
                    logging.exception("Failed to send WeChat notification")

    if user_data.get("auto_submit"):
        logging.info(f"Auto-submit enabled for {user_no}, submitting {output_filename}")
        success, message, failed_items = order_service.submit_pending_order(user_data, data)
        logging.info(f"Auto-submit result for {user_no}: success={success}, message={message}")
        if success and not failed_items:
            try:
                os.remove(output_path)
            except OSError as exc:
                logging.warning(f"Failed to remove pending order {output_path}: {exc}")
        else:
            logging.error(f"Auto-submit failed for {user_no}: {failed_items}")
            failed_by_date = {}
            for item in failed_items:
                if isinstance(item, dict) and item.get("date"):
                    failed_by_date.setdefault(item["date"], []).append(item)
            for day_info in data.values():
                if not isinstance(day_info, dict):
                    continue
                day_info.pop("failed_items", None)
                items = failed_by_date.get(day_info.get("date"))
                if items:
                    day_info["failed_items"] = [
                        {
                            "meal": item.get("meal"),
                            "meal_label": item.get("meal_label"),
                            "name": item.get("name"),
                            "reason": item.get("reason"),
                        }
                        for item in items
                    ]
            try:
                with open(output_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
            except OSError as exc:
                logging.warning(f"Failed to update pending order {output_path}: {exc}")

            user_email = user_data.get("email")
            if user_email:
                # Always render the full planned order so the notification
                # still shows every dish even when the submission failed
                # before the ordering system returned detail rows.
                body = genorder_html.generate_failure_html(
                    data, user_no, target_monday, output_filename, message, failed_items
                )
                send_email(f"自动订餐自动提交失败 - {user_no}", body, user_email)


def schedule_run(week="current"):
    for user_file in USERS_DIR.glob("*.json"):
        try:
            with open(user_file, "r", encoding="utf-8") as f:
                user_data = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logging.warning("读取用户配置失败 %s: %s", user_file, exc)
            continue

        if not user_data.get("allow_use_ai"):
            logging.info("跳过用户 %s：未启用 allow_use_ai", user_file.name)
            continue

        run_one(user_file, week=week)


QFAN_POLL_INTERVAL = 10
QFAN_HISTORY_WEEKS = 5
QFAN_WISH_MAX_LEN = 6
QFAN_SLOT_COUNT = 2
QFAN_WISHES_PER_SLOT = 3
# Wish weights: 志愿一 3、志愿二 2、志愿三 1.  Used when several users compete
# for the same dish at different wish ranks.
QFAN_WISH_WEIGHTS = (3, 2, 1)
# Available portions = (maxcount - ydcount - ordernum) * 1.2.
QFAN_STOCK_MULTIPLIER = 1.2
# A meal must expose more than this many orderable dishes; a not-yet-updated
# menu often only shows a single always-present set meal (套餐).
QFAN_MIN_DISHES_PER_MEAL = 5


def default_priority_for_userno(user_no):
    """Default qfan priority derived from the 2nd and 3rd digits of the id.

    e.g. 2241112 -> -24. Higher priority runs first, so older grades
    (smaller digits) grab their meals before younger ones.
    """
    digits = str(user_no or "").strip()
    if len(digits) >= 3 and digits[1:3].isdigit():
        return -int(digits[1:3])
    return 0


def get_user_priority(user_data):
    """Return a user's qfan priority, falling back to the default."""
    raw = user_data.get("priority")
    if isinstance(raw, bool):
        raw = None
    if raw is not None:
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    return float(default_priority_for_userno(user_data.get("UserNO")))


def qfan_target_date(today=None):
    """Return the target menu date: 下下周三.

    When triggered on a Saturday this is today + 11 days.
    """
    today = today or date.today()
    monday = today - timedelta(days=today.weekday())
    return monday + timedelta(days=16)


def _normalize_qfan_slots(raw_slots):
    slots = []
    if isinstance(raw_slots, list):
        for raw_slot in raw_slots[:QFAN_SLOT_COUNT]:
            wishes = []
            if isinstance(raw_slot, list):
                for raw_wish in raw_slot[:QFAN_WISHES_PER_SLOT]:
                    wish = str(raw_wish or "").strip()
                    if len(wish) > QFAN_WISH_MAX_LEN:
                        logging.warning(
                            "抢菜：忽略超过 %d 个字的志愿 %s",
                            QFAN_WISH_MAX_LEN,
                            wish,
                        )
                        wish = ""
                    wishes.append(wish)
            while len(wishes) < QFAN_WISHES_PER_SLOT:
                wishes.append("")
            slots.append(wishes)
    while len(slots) < QFAN_SLOT_COUNT:
        slots.append([""] * QFAN_WISHES_PER_SLOT)
    return slots


def _menu_names(menu):
    names = set()
    for meal_key, _meal_code in wxapi.MEAL_TYPES:
        for item in menu.get(meal_key) or []:
            if isinstance(item, dict) and item.get("name"):
                names.add(str(item["name"]))
    return names


def _qfan_history_from_menu_store(limit=QFAN_HISTORY_WEEKS):
    weeks = {}
    try:
        menu_files = sorted(Path(MENUS_DIR).glob("*.json"), reverse=True)[:limit]
    except OSError:
        return weeks
    for path in menu_files:
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        days = payload.get("days") or {}
        names = set()
        for day_menu in days.values():
            if isinstance(day_menu, dict):
                names.update(_menu_names(day_menu))
        if names:
            weeks[path.stem] = sorted(names)
    return weeks


def _load_qfan_history():
    history = {"updated_at": None, "weeks": {}}
    if os.path.exists(QFAN_HISTORY_FILE):
        try:
            with open(QFAN_HISTORY_FILE, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, dict):
                weeks = payload.get("weeks")
                if isinstance(weeks, dict):
                    history["weeks"] = {
                        str(key): [str(name) for name in value]
                        for key, value in weeks.items()
                        if isinstance(value, list)
                    }
                history["updated_at"] = payload.get("updated_at")
        except (OSError, json.JSONDecodeError) as exc:
            logging.warning("抢菜：读取历史菜单失败: %s", exc)

    # Default history: union of the last 5 weekly menus already on disk.
    if not history["weeks"]:
        history["weeks"] = _qfan_history_from_menu_store()
    return history


def _save_qfan_history(history):
    try:
        QFAN_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = QFAN_HISTORY_FILE.with_suffix(QFAN_HISTORY_FILE.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=4)
        os.replace(tmp_path, QFAN_HISTORY_FILE)
    except OSError as exc:
        logging.warning("抢菜：保存历史菜单失败: %s", exc)


def _update_qfan_history(menu, target_date):
    history = _load_qfan_history()
    week_start = target_date - timedelta(days=target_date.weekday())
    week_key = week_start.isoformat()
    weeks = history.setdefault("weeks", {})
    names = set(weeks.get(week_key) or [])
    names.update(_menu_names(menu))
    weeks[week_key] = sorted(names)

    latest_keys = sorted(weeks.keys(), reverse=True)[:QFAN_HISTORY_WEEKS]
    history["weeks"] = {key: weeks[key] for key in latest_keys}
    history["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _save_qfan_history(history)


def get_qfan_history_names():
    """Return the union of all dish names kept in the history file."""
    names = set()
    for week_names in _load_qfan_history().get("weeks", {}).values():
        names.update(week_names)
    return sorted(names)


def _qfan_prepare(user_data):
    authinfo = AuthInfo()
    authinfo.user_no = user_data.get("UserNO")
    try:
        BindWeChat(
            open_id=authinfo.openid,
            userno=user_data.get("UserNO"),
            pwd=user_data.get("pwd"),
            jsessionid=authinfo.jsessionid,
        )
    except Exception:
        logging.exception("抢菜：微信绑定失败 (%s)", user_data.get("UserNO"))
        return None

    authinfo.auth_by_openid()
    if user_data.get("center_id"):
        authinfo.center_id = str(user_data.get("center_id"))

    if not authinfo.token:
        logging.error("抢菜：认证失败 (%s)", user_data.get("UserNO"))
        _qfan_unbind(authinfo)
        return None
    return authinfo


def _qfan_unbind(authinfo):
    try:
        UnBindWeChat(
            userno=authinfo.user_no,
            jsessionid=authinfo.jsessionid,
            x_access_token=authinfo.token,
            center_id=authinfo.center_id,
        )
    except Exception:
        logging.exception("抢菜：微信解绑失败 (%s)", authinfo.user_no)


def _qfan_orderable_foods(menu, meal_key):
    return [
        food
        for food in (menu.get(meal_key) or [])
        if isinstance(food, dict)
        and food.get("id")
        and food.get("name")
        and not food.get("ydflag")
    ]


def _qfan_menu_ready(menu):
    """Only treat the menu as released once a meal has real dishes.

    An outdated menu can still expose a single always-present set meal, so a
    meal must contain more than QFAN_MIN_DISHES_PER_MEAL orderable dishes.
    """
    if not menu:
        return False
    for meal_key, _meal_code in wxapi.MEAL_TYPES:
        if len(_qfan_orderable_foods(menu, meal_key)) > QFAN_MIN_DISHES_PER_MEAL:
            return True
    return False


def _qfan_wait_for_menu(authinfo, target_date, timeout):
    interval = QFAN_POLL_INTERVAL
    date_str = target_date.isoformat()
    started = time.monotonic()

    while True:
        elapsed = time.monotonic() - started
        if timeout and elapsed >= timeout:
            logging.error("抢菜轮询超时（%s 秒），未能获取 %s 的菜单", timeout, date_str)
            return None

        try:
            menu = wxapi.get_order_food_list(authinfo, date_str)
        except Exception as exc:
            logging.warning("抢菜：获取 %s 菜单失败: %s", date_str, exc)
            menu = None

        if _qfan_menu_ready(menu):
            logging.info("抢菜：已获取到 %s 的菜单", date_str)
            return menu

        if timeout:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                logging.error("抢菜轮询超时（%s 秒），未能获取 %s 的菜单", timeout, date_str)
                return None
            time.sleep(min(interval, remaining))
        else:
            time.sleep(interval)


def _qfan_remaining_capacity(food):
    """Available portions for a dish: (maxcount - ydcount - ordernum) * 1.1.

    ``None`` means the menu did not expose stock numbers, so the dish is
    treated as unlimited.  ``ordernum`` is the current user's own ordered
    quantity and is subtracted when present.
    """
    try:
        maxcount = float(food.get("maxcount"))
        ydcount = float(food.get("ydcount"))
    except (TypeError, ValueError):
        return None
    try:
        ordernum = float(food.get("ordernum") or 0)
    except (TypeError, ValueError):
        ordernum = 0.0

    remaining = maxcount - ydcount - ordernum
    if remaining < 0:
        remaining = 0
    return int(remaining * QFAN_STOCK_MULTIPLIER)


def _qfan_meal_capacities(menu):
    """Build ``{meal: {food_id: available_portion}}`` from the menu snapshot."""
    capacities = {}
    for meal_key, _meal_code in wxapi.MEAL_TYPES:
        capacities[meal_key] = {
            food.get("id"): _qfan_remaining_capacity(food)
            for food in _qfan_orderable_foods(menu, meal_key)
        }
    return capacities


def _qfan_match_food(wish, foods, capacities):
    """Return the first dish whose name contains ``wish`` and still has stock."""
    if not wish or len(wish) > QFAN_WISH_MAX_LEN:
        return None
    for food in foods:
        if wish not in str(food.get("name")):
            continue
        capacity = capacities.get(food.get("id"))
        if capacity is None or capacity > 0:
            return food
    return None


def _qfan_weighted_sample(candidates, count):
    """Draw ``count`` candidates without replacement, weighted by wish rank."""
    pool = list(candidates)
    chosen = []
    while pool and len(chosen) < count:
        weights = [QFAN_WISH_WEIGHTS[rank] for _slot_key, rank, _food in pool]
        picked = random.choices(pool, weights=weights, k=1)[0]
        chosen.append(picked)
        pool.remove(picked)
    return chosen


def _qfan_allocate_meal(foods, slot_requests, capacities):
    """Assign at most one dish per slot for a single meal.

    ``slot_requests`` is a list of ``(slot_key, wishes)``.  Every slot bids its
    best still-feasible wish.  When a dish is oversubscribed the winners are
    drawn weighted by wish rank (志愿一 3、志愿二 2、志愿三 1), and the losers
    fall back to their next wish in the following round.  ``capacities`` is
    mutated in place so upper priority tiers consume the shared stock first.
    """
    assigned = {}
    pending = list(slot_requests)

    while pending:
        proposals = {}
        for slot_key, wishes in pending:
            for rank in range(QFAN_WISHES_PER_SLOT):
                food = _qfan_match_food(wishes[rank], foods, capacities)
                if food is not None:
                    proposals.setdefault(food.get("id"), []).append(
                        (slot_key, rank, food)
                    )
                    break

        if not proposals:
            break

        made_progress = False
        for food_id, candidates in proposals.items():
            if not candidates:
                continue
            capacity = capacities.get(food_id)
            if capacity is None or len(candidates) <= capacity:
                chosen = candidates
            else:
                chosen = _qfan_weighted_sample(candidates, capacity)

            if capacity is not None:
                capacities[food_id] = max(capacity - len(chosen), 0)

            for slot_key, _rank, food in chosen:
                if slot_key not in assigned:
                    assigned[slot_key] = food
                    made_progress = True

        if not made_progress:
            break

        pending = [
            (slot_key, wishes)
            for slot_key, wishes in pending
            if slot_key not in assigned
        ]

    return assigned


def _qfan_build_tier_orders(tier, menu, capacities, order_date):
    """Allocate every meal of one day for a priority tier."""
    orders_by_index = {index: [] for index in range(len(tier))}
    for meal_key, meal_code in wxapi.MEAL_TYPES:
        foods = _qfan_orderable_foods(menu, meal_key)
        slot_requests = []
        for index, member in enumerate(tier):
            for slot_index, wishes in enumerate(member["slots"]):
                slot_requests.append(((index, slot_index), wishes))

        assigned = _qfan_allocate_meal(
            foods, slot_requests, capacities[meal_key]
        )
        for (index, _slot_index), food in assigned.items():
            orders_by_index[index].append(
                {
                    "date": order_date.isoformat(),
                    "meal": meal_key,
                    "meal_code": meal_code,
                    "id": food.get("id"),
                    "name": food.get("name"),
                    "price": food.get("price"),
                }
            )
    return orders_by_index


def _qfan_submit(authinfo, orders):
    if not orders:
        logging.info("抢菜：用户 %s 没有匹配到菜品", authinfo.user_no)
        return False

    data = ",".join(
        f"{order['date']}~{order['meal_code']}~{order['id']}~1~'"
        for order in orders
    )
    try:
        response = wxapi.set_order(authinfo, data)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        ok = response.status_code == 200 and wxapi.response_is_success(payload)
        if ok:
            logging.info(
                "抢菜：用户 %s 下单成功 (%s)",
                authinfo.user_no,
                ", ".join(str(order["name"]) for order in orders),
            )
        else:
            logging.error(
                "抢菜：用户 %s 下单失败 HTTP %s: %s",
                authinfo.user_no,
                response.status_code,
                response.text[:300],
            )
        return ok
    except Exception:
        logging.exception("抢菜：用户 %s 下单异常", authinfo.user_no)
        return False


def _record_qfan_time(target_date):
    """Append the grab timestamp (target date, local time to the second)."""
    try:
        QFAN_TIME_FILE.parent.mkdir(parents=True, exist_ok=True)
        line = f"{target_date.isoformat()},{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        with open(QFAN_TIME_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError as exc:
        logging.warning("抢菜：写入抢菜时间失败: %s", exc)


def run_qfan(timeout=0):
    """Grab next-next Wednesday's meals using per-user slot preferences."""
    target_date = qfan_target_date()
    logging.info("抢菜：目标日期 %s", target_date.isoformat())

    candidates = []
    for user_file in sorted(USERS_DIR.glob("*.json")):
        try:
            with open(user_file, "r", encoding="utf-8") as f:
                user_data = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logging.warning("抢菜：读取用户配置失败 %s: %s", user_file, exc)
            continue
        if user_data.get("qfan") is True:
            candidates.append(user_data)

    # Higher priority first; equal priorities keep the stable file order.
    candidates.sort(key=get_user_priority, reverse=True)

    logging.info("抢菜：共 %d 个用户启用了抢菜", len(candidates))
    if not candidates:
        return

    prepared = []
    for user_data in candidates:
        authinfo = _qfan_prepare(user_data)
        if authinfo is None:
            continue
        prepared.append(
            {
                "user_data": user_data,
                "authinfo": authinfo,
                "priority": get_user_priority(user_data),
                "slots": _normalize_qfan_slots(user_data.get("qfan_slots")),
            }
        )

    if not prepared:
        logging.error("抢菜：没有可用的用户认证信息，退出")
        return

    # From here on every prepared account is bound to this process. Tell the
    # web server so it can refuse requests that would rebind (kick) them.
    try:
        qfan_status.mark_running(
            [member["user_data"].get("UserNO") for member in prepared]
        )
    except OSError:
        logging.exception("抢菜：写入运行状态失败，主系统将无法拦截顶号操作")

    try:
        # Wednesday is only the release sentinel: once its menu is published
        # the whole target week is out, so we can grab every day/meal.
        sentinel_menu = _qfan_wait_for_menu(
            prepared[0]["authinfo"], target_date, timeout
        )
        if sentinel_menu is None:
            logging.error("抢菜：未能获取目标菜单，退出")
            return

        week_start = target_date - timedelta(days=target_date.weekday())
        day_menus = {}
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            day_str = day.isoformat()
            if day == target_date:
                menu = sentinel_menu
            else:
                try:
                    menu = wxapi.get_order_food_list(
                        prepared[0]["authinfo"], day_str
                    )
                except Exception as exc:
                    logging.warning("抢菜：获取 %s 菜单失败: %s", day_str, exc)
                    menu = None
            if _qfan_menu_ready(menu):
                day_menus[day] = menu
            else:
                logging.warning("抢菜：%s 的菜单未就绪，跳过", day_str)

        # Stock is per dish per day and shared across priority tiers:
        # upper tiers consume it first.
        capacities = {
            day: _qfan_meal_capacities(menu)
            for day, menu in day_menus.items()
        }
        grabbed = False
        cursor = 0
        while cursor < len(prepared):
            priority = prepared[cursor]["priority"]
            tier = []
            while cursor < len(prepared) and prepared[cursor]["priority"] == priority:
                tier.append(prepared[cursor])
                cursor += 1

            logging.info(
                "抢菜：开始 Priority=%s 层级，共 %d 位用户",
                priority,
                len(tier),
            )

            try:
                orders_by_index = {index: [] for index in range(len(tier))}
                for day, menu in day_menus.items():
                    day_orders = _qfan_build_tier_orders(
                        tier, menu, capacities[day], day
                    )
                    for index in range(len(tier)):
                        orders_by_index[index].extend(day_orders[index])

                # Same tier: build every request first, then fire them together.
                with ThreadPoolExecutor(max_workers=max(1, len(tier))) as executor:
                    futures = {
                        executor.submit(
                            _qfan_submit,
                            member["authinfo"],
                            orders_by_index[tier_index],
                        ): member
                        for tier_index, member in enumerate(tier)
                    }
                    for future in as_completed(futures):
                        member = futures[future]
                        try:
                            ok = future.result()
                        except Exception:
                            logging.exception(
                                "抢菜：处理用户 %s 失败，继续",
                                member["user_data"].get("UserNO"),
                            )
                            ok = False
                        if ok and not grabbed:
                            _record_qfan_time(target_date)
                            grabbed = True
            except Exception:
                logging.exception("抢菜：Priority=%s 层级处理失败，继续下一层", priority)

            # The next tier only starts after every request above has returned.
            logging.info("抢菜：Priority=%s 层级已全部返回", priority)

        # Record the whole week's dish names so the WebUI hints span the same
        # days we actually tried to grab.
        combined_menu = {}
        for menu in day_menus.values():
            for meal_key, _meal_code in wxapi.MEAL_TYPES:
                combined_menu.setdefault(meal_key, []).extend(
                    menu.get(meal_key) or []
                )
        _update_qfan_history(combined_menu, target_date)
    finally:
        try:
            qfan_status.clear_running()
        except OSError:
            logging.exception("抢菜：清除运行状态失败")
        for member in prepared:
            _qfan_unbind(member["authinfo"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    parser = argparse.ArgumentParser(
        description="wxdc main script for Auto Ordering."
    )
    parser.add_argument('--runschedule', action='store_true', 
                        help='Run Scheduled Auto Order')
    parser.add_argument('--runone', action='store_true', 
                        help='Run One User (use with --user <user_no> )')
    parser.add_argument('--user', type=str, 
                        help='user_no (use with --runone)')
    parser.add_argument('--week', choices=['current', 'next'], default='current',
                        help='current: Friday run for the coming Monday (keys 1-7); '
                             'next: Sunday advance run for the week after (keys 8-14)')
    parser.add_argument('--qfan', action='store_true',
                        help='Grab next-next Wednesday meals using slot preferences')
    parser.add_argument('--timeout', type=int, default=0,
                        help='qfan polling timeout in seconds (0 = unlimited)')

    args = parser.parse_args()

    # 只有当两个参数都提供时才执行 b()
    if args.runone and args.user is not None:
        run_one(USERS_DIR / f"{args.user}.json", week=args.week)
    elif args.runschedule:
        schedule_run(week=args.week)
    elif args.qfan:
        run_qfan(timeout=args.timeout)
    else:
        parser.print_help()
