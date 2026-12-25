import requests
import time
import threading
import json
import os
import re
import urllib.parse
from datetime import datetime

# ==================== 只需改这里 ====================

# 1. 抢课开始时间 (精确到秒)
START_TIME = "2026-06-25 00:20:59"  # TODO: 改这里

# 2. 你的学号
STUDENT_CODE = "YOUR_STUDENT_ID"

# 3. 默认参数 (如果 curl 里没解析出来，用这些兜底)
DEFAULT_CAMPUS = "2"
DEFAULT_IS_MAJOR = "1"

# 4. 你的狩猎列表
#    【普通课】不设 group，直接抢：
#      {"name": "课名", "class_id": "teachingClassID"}
#
#    【优先级备选】同 group 的课按 priority 从小到大依次尝试，
#                   前一个失败(冲突/满员)才启动下一个，前一个成功则备选自动取消：
#      {"name": "首选", "class_id": "xxx", "group": "概率论", "priority": 1},
#      {"name": "备选", "class_id": "yyy", "group": "概率论", "priority": 2},
#
#    每门课还可单独指定 batch_code / teaching_class_type
COURSE_LIST = [
    # === 中国近现代史纲要 (单门，直接抢) ===
    {"name": "中国近现代史纲要-林岩", "class_id": "2627100999"},

    # === 概率论 (单门，直接抢) ===
    {"name": "概率论-刘崇春", "class_id": "2627104125"},

    # === 体育 (乒乓 > 散打 > 体能，都不行就放弃) ===
    {"name": "体育-乒乓球-刘鑫", "class_id": "2627106525", "group": "体育", "priority": 1},
    {"name": "体育-散打-甘雷",   "class_id": "2627106521", "group": "体育", "priority": 2},
    {"name": "体育-体能-温柳静", "class_id": "2627106527", "group": "体育", "priority": 3},

    # === 物理学实验 (黎晋良优先，不要胡翠英和孟庆霞) ===
    {"name": "物理实验-黎晋良",   "class_id": "2627105205", "group": "物理实验", "priority": 1},
    {"name": "物理实验-薛凤",     "class_id": "2627105206", "group": "物理实验", "priority": 2},
    {"name": "物理实验-白雪",     "class_id": "2627105207", "group": "物理实验", "priority": 3},
    {"name": "物理实验-卿健",     "class_id": "2627102505", "group": "物理实验", "priority": 4},
    {"name": "物理实验-乐松",     "class_id": "2627102507", "group": "物理实验", "priority": 5},
    {"name": "物理实验-冯紫微",   "class_id": "2627102506", "group": "物理实验", "priority": 6},

    # === MATLAB (刘崇春优先) ===
    {"name": "MATLAB-刘崇春",   "class_id": "2627104127", "group": "MATLAB", "priority": 1},
    {"name": "MATLAB-闵飞炎",   "class_id": "2627100614", "group": "MATLAB", "priority": 2},

    # === MATLAB实验 (刘崇春优先) ===
    {"name": "MATLAB实验-刘崇春", "class_id": "2627104128", "group": "MATLAB实验", "priority": 1},
    {"name": "MATLAB实验-闵飞炎", "class_id": "2627100163", "group": "MATLAB实验", "priority": 2},

    # === 模拟电子技术 ===
    {"name": "模电-冯元华", "class_id": "2627100615", "group": "模电", "priority": 1},
    {"name": "模电-杨梓铎", "class_id": "2627104123", "group": "模电", "priority": 2},

    # === 电路分析CAI ===
    {"name": "电路CAI-冯元华", "class_id": "2627100616", "group": "电路CAI", "priority": 1},
    {"name": "电路CAI-杨梓铎", "class_id": "2627100649", "group": "电路CAI", "priority": 2},

    # === 信号与系统 ===
    {"name": "信号-骆爱文", "class_id": "2627100082", "group": "信号", "priority": 1},
    {"name": "信号-谢汇强", "class_id": "2627100084", "group": "信号", "priority": 2},
]

# ====================================================

URL = "https://jwxk.jnu.edu.cn/xsxkapp/sys/xsxkapp/elective/volunteer.do"

def parse_curl_file(filepath):
    """从 curl 文本文件提取 Cookie, Token, batch_map, course_type_map。
    支持两种 curl: 查询接口(querySetting=) 和 提交接口(addParam=)
    返回: (cookie, token, batch_map, course_type_map)
      course_type_map: {class_id: teachingClassType}  从 addParam 中提取
    """
    with open(filepath, 'r', encoding='utf-8') as f:
        text = f.read()

    curl_blocks = re.split(r"(?=curl\s+'https?://)", text)

    cookie = None
    token = None
    batch_map = {}
    course_type_map = {}

    for block in curl_blocks:
        if not re.search(r"jwxk\.jnu\.edu\.cn", block):
            continue

        # 支持两种 cookie 格式: -H 'cookie: ...' (Chrome) 和 -b '...' (Edge)
        cm = re.search(r"(?:-H\s+'|--header\s+')cookie:\s*(.+?)'", block, re.IGNORECASE)
        if not cm:
            cm = re.search(r"-b\s+'([^']+)'", block)
        if cm and not cookie:
            cookie = cm.group(1).strip()

        tm = re.search(r"(?:-H\s+'|--header\s+')token:\s*(.+?)'", block, re.IGNORECASE)
        if tm and not token:
            token = tm.group(1).strip()

        dm = re.search(r"--data-raw\s+'([^']+)'", block)
        if not dm:
            continue

        raw_data = dm.group(1)

        # 尝试两种参数格式: querySetting= 和 addParam=
        for param_name in ['querySetting', 'addParam']:
            pm = re.search(rf"{param_name}=([^&]+)", raw_data)
            if not pm:
                continue
            try:
                decoded = urllib.parse.unquote(pm.group(1))
                param_json = json.loads(decoded)
            except Exception:
                continue

            data = param_json.get('data', {})
            bc = data.get('electiveBatchCode', '')
            tct = data.get('teachingClassType', '')
            cid = data.get('teachingClassId', '')
            campus = data.get('campus', DEFAULT_CAMPUS)

            if bc:
                batch_map[bc] = {
                    "teachingClassType": tct,
                    "campus": campus,
                }
            # 从 addParam (提交接口) 提取每个 class_id 的真实 teachingClassType
            if param_name == 'addParam' and cid and tct:
                course_type_map[cid] = tct

            break  # 一个 curl 只取一种参数

    return cookie, token, batch_map, course_type_map


def resolve_batch(course, batch_map, course_type_map=None):
    """返回 (batch_code, teachingClassType, campus)"""
    cid = course.get('class_id', '')

    # 课程手动指定的值总是最优先
    manual_tct = course.get('teaching_class_type')
    manual_bc = course.get('batch_code')
    manual_campus = course.get('campus')

    # 确定 batch_code
    if manual_bc:
        bc = manual_bc
    elif batch_map:
        bc = list(batch_map.keys())[0]
    else:
        bc = 'unknown'

    # 确定 teachingClassType
    if manual_tct:
        tct = manual_tct
    elif bc in batch_map:
        tct = batch_map[bc].get('teachingClassType', 'FANKC')
    else:
        tct = 'FANKC'

    # 确定 campus
    if manual_campus:
        campus = manual_campus
    elif bc in batch_map:
        campus = batch_map[bc].get('campus', DEFAULT_CAMPUS)
    else:
        campus = DEFAULT_CAMPUS

    return bc, tct, campus


def load_config():
    curl_file = None
    for name in ['curl_input.txt', 'curl.txt', 'curls.txt']:
        if os.path.exists(name):
            curl_file = name
            break

    if curl_file:
        print(f"[*] 从 {curl_file} 解析配置...")
        cookie, token, batch_map, course_type_map = parse_curl_file(curl_file)
        if cookie:
            print(f"[*] Cookie: {cookie[:50]}...")
        if token:
            print(f"[*] Token: {token}")
        for bc, info in batch_map.items():
            print(f"[*] 批次 {bc[:12]}... type={info['teachingClassType']} campus={info['campus']}")
        if course_type_map:
            print(f"[*] 课程类型映射: {len(course_type_map)} 门")
            for cid, tct in course_type_map.items():
                print(f"      {cid} -> {tct}")
    else:
        print("[!] 未找到 curl_input.txt，请创建并粘贴 curl 命令")
        cookie, token, batch_map, course_type_map = None, None, {}, {}

    return cookie, token, batch_map, course_type_map


def build_groups(course_list):
    """
    分析 COURSE_LIST，返回:
      independent: 无 group 的课程列表
      groups: {group_name: [sorted courses by priority]}
    """
    independent = []
    groups = {}

    for c in course_list:
        g = c.get('group')
        if g:
            groups.setdefault(g, []).append(c)
        else:
            independent.append(c)

    for g in groups:
        groups[g].sort(key=lambda x: x.get('priority', 99))

    return independent, groups


def wait_until_start():
    print(f"\n[{datetime.now()}] 等待开抢: {START_TIME} (提前2秒发包)")
    try:
        target_time = datetime.strptime(START_TIME, "%Y-%m-%d %H:%M:%S").timestamp() - 2  # 提前2秒开始疯狂发包
    except ValueError:
        print(f"[FATAL] START_TIME 格式错误: {START_TIME}")
        print("        正确格式: 2026-06-25 09:59:59")
        raise SystemExit(1)

    while True:
        now = time.time()
        if now >= target_time:
            print(f"\n[{datetime.now()}] 提前2秒！！！发起进攻！！！\n")
            return
        remaining = target_time - now
        if remaining > 5:
            print(f"\r倒计时: {int(remaining)}s", end="", flush=True)
            time.sleep(0.1)
        else:
            time.sleep(0.01)


def create_session(cookie, token):
    s = requests.Session()
    s.headers.update({
        'accept': 'application/json, text/javascript, */*; q=0.01',
        'accept-language': 'zh-CN,zh;q=0.9',
        'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'cookie': cookie,
        'dnt': '1',
        'origin': 'https://jwxk.jnu.edu.cn',
        'referer': f'https://jwxk.jnu.edu.cn/xsxkapp/sys/xsxkapp/*default/grablessons.do?token={token}',
        'token': token,
        'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'x-requested-with': 'XMLHttpRequest',
    })
    return s


def parse_response(resp, c_name):
    """
    解析服务端返回，返回 (status, detail)。
    status: "success" | "fail" | "retry" | "auth_fail"
    """
    raw_text = resp.text

    # === 检测 HTML 响应 (说明被重定向到登录页/CAS) ===
    if '<html' in raw_text.lower() or '<!DOCTYPE html>' in raw_text:
        return "auth_fail", "服务端返回HTML(登录重定向)，Cookie/Token已过期！"

    # 尝试解析 JSON
    try:
        rj = resp.json()
        code = str(rj.get('code', ''))
        msg = str(rj.get('msg', ''))
        raw = json.dumps(rj, ensure_ascii=False)
    except Exception:
        msg = raw_text
        code = ''
        raw = raw_text

    # === 成功状态 ===
    success_keywords = ['成功', '选课成功', '操作成功']
    already_keywords = ['已选', '已经选', '已选课']

    if any(kw in msg for kw in success_keywords) or any(kw in raw for kw in success_keywords):
        return "success", f"抢课成功! code={code} msg={msg[:60]}"
    if any(kw in msg for kw in already_keywords) or any(kw in raw for kw in already_keywords):
        return "success", f"已选过(也算成功) code={code} msg={msg[:60]}"

    # === 失败状态 (触发备选) — 只有真正无解的情况 ===
    fail_keywords = ['冲突', 'conflict', '时间冲突']

    if any(kw in msg for kw in fail_keywords) or any(kw in raw for kw in fail_keywords):
        return "fail", f"时间冲突, code={code} msg={msg[:60]}"

    # === 认证失败 (只判明确的认证失效) ===
    auth_fail_keywords = ['登录失效', 'token过期', '未登录', '请先登录', 'expired']
    if any(kw in msg for kw in auth_fail_keywords) or any(kw in raw for kw in auth_fail_keywords):
        return "auth_fail", f"认证失效! code={code} msg={msg[:60]}"

    # === 需要重试的状态 (选课未开始 / 满员等人退课 / 系统繁忙 / code=2) ===
    retry_keywords = ['未开始', '不在选课时间', '未到选课时间', '系统繁忙', '请稍后', '超时', '不在选课开放时间']
    full_keywords = ['已满', '满员', '容量已满', '人数已满', '选课人数已满']
    # code=2 通常表示不在选课时间范围
    if any(kw in msg for kw in retry_keywords) or any(kw in raw for kw in retry_keywords) or code == '2':
        return "retry", f"未开始/繁忙, code={code} msg={msg[:60]}"
    if any(kw in msg for kw in full_keywords) or any(kw in raw for kw in full_keywords):
        return "retry", f"课程已满(等人退课继续刷), code={code} msg={msg[:60]}"

    # === 未知状态，保守重试 ===
    return "retry", f"未知状态 code={code} msg={msg[:80]}"


def snatch_one(course, cookie, token, batch_map, course_type_map, cancel_event):
    """
    抢一门课，循环直到成功/失败/被取消。
    cancel_event: 外部可 set() 来取消这个线程（被更高优先级替代）
    返回: "success" | "fail" | "cancelled"
    """
    c_name = course['name']
    c_id = course['class_id']
    batch_code, teaching_class_type, campus = resolve_batch(course, batch_map, course_type_map)

    session = create_session(cookie, token)

    payload_data = {
        "operationType": "1",
        "studentCode": STUDENT_CODE,
        "electiveBatchCode": batch_code,
        "teachingClassId": c_id,
        "isMajor": DEFAULT_IS_MAJOR,
        "campus": campus,
        "teachingClassType": teaching_class_type,
    }
    form_data = {
        'addParam': json.dumps({"data": payload_data}, separators=(',', ':'))
    }

    print(f"--> [{c_name}] 启动 | batch={batch_code[:8]}...")

    retry_count = 0
    html_count = 0  # 连续收到 HTML 响应的次数
    while True:
        if cancel_event and cancel_event.is_set():
            print(f"--- [{c_name}] 已被更高优先级课程替代，取消")
            return "cancelled"

        try:
            resp = session.post(URL, data=form_data, timeout=5)
            status, detail = parse_response(resp, c_name)

            # 控制打印频率：HTML/重试状态每 10 次才打印一次，避免刷屏
            retry_count += 1
            should_print = (status in ("success", "fail", "auth_fail")
                           or retry_count <= 3
                           or retry_count % 10 == 0)
            if should_print:
                print(f"[{c_name}] HTTP{resp.status_code} | {detail} (第{retry_count}次)")

            if status == "success":
                print(f"★★★★★★ [{c_name}] 抢课成功！！！ ★★★★★★")
                return "success"
            elif status == "fail":
                print(f"xx [{c_name}] 失败，停止重试")
                return "fail"
            elif status == "auth_fail":
                print(f"!! [{c_name}] Cookie/Token 失效！！！")
                return "auth_fail"  # 不触发备选，换课也没用
            elif status == "retry":
                # 连续 HTML 防死循环
                if 'HTML' in detail:
                    html_count += 1
                    if html_count > 3:
                        print(f"!! [{c_name}] 连续 {html_count} 次返回HTML，Cookie可能过期，停止重试")
                        return "fail"
                else:
                    html_count = 0

                # 未知状态超过 30 次放弃（约 10 秒）
                if '未知' in detail and retry_count > 30:
                    print(f"?? [{c_name}] 未知状态超过30次，放弃")
                    return "fail"

                time.sleep(0.3)

        except requests.exceptions.Timeout:
            if retry_count % 10 == 0:
                print(f"[{c_name}] 请求超时，重试... (第{retry_count}次)")
            time.sleep(0.3)
        except requests.exceptions.ConnectionError as e:
            print(f"[{c_name}] 连接错误: {e}")
            time.sleep(1)
        except requests.exceptions.RequestException as e:
            print(f"[{c_name}] 请求异常: {e}")
            time.sleep(0.5)
        except Exception as e:
            print(f"[{c_name}] 未知异常: {e}")
            time.sleep(0.5)


def run_group_chain(group_name, courses, cookie, token, batch_map, course_type_map):
    """
    按优先级链式执行一组课程：
    先跑 priority 最小的，失败则启动下一个，成功则取消后续所有。
    """
    print(f"\n[GROUP] {group_name}: {len(courses)} 个备选, 优先顺序: {[c['name'] for c in courses]}")

    cancel_events = [threading.Event() for _ in courses]  # 预创建，避免竞态
    threads = []
    results = [None] * len(courses)

    for i in range(len(courses)):
        def make_target(idx):
            def run():
                # 不是第一个：等前一个跑完
                if idx > 0:
                    threads[idx - 1].join()
                    if results[idx - 1] == "success":
                        cancel_events[idx].set()  # 首选成了，取消备选
                        results[idx] = "cancelled"
                        return
                    elif results[idx - 1] == "auth_fail":
                        # Cookie过期换课也没用，直接停
                        cancel_events[idx].set()
                        results[idx] = "cancelled"
                        return
                    # "fail" 才继续下一个备选
                results[idx] = snatch_one(courses[idx], cookie, token, batch_map, course_type_map, cancel_events[idx])
            return run

        t = threading.Thread(target=make_target(i))
        threads.append(t)

    # 先全部创建完再启动，避免 threads[idx-1] 还未 append 的竞态
    for t in threads:
        t.start()
        time.sleep(0.03)

    for t in threads:
        t.join()

    final = [courses[i]['name'] for i, r in enumerate(results) if r == "success"]
    if final:
        print(f"[GROUP] {group_name}: 最终成功 -> {final[0]}")
    else:
        print(f"[GROUP] {group_name}: 全部失败。")


def main():
    try:
        cookie, token, batch_map, course_type_map = load_config()
    except Exception as e:
        print(f"\n[FATAL] 读取配置失败: {e}")
        return

    if not cookie or not token:
        print("\n[FATAL] Cookie/Token 缺失，无法继续。")
        print("请创建 curl_input.txt 并粘贴浏览器抓取的 curl 命令。")
        return

    independent, groups = build_groups(COURSE_LIST)

    print(f"\n[*] 课程分析:")
    print(f"    普通课 (直接抢): {len(independent)} 门")
    print(f"    优先级组: {len(groups)} 组")
    for gname, gcourses in groups.items():
        names = " > ".join([c['name'] for c in gcourses])
        print(f"      {gname}: {names}")

    try:
        wait_until_start()
    except KeyboardInterrupt:
        print("\n\n[!] 用户取消")
        return

    all_threads = []

    # 普通课：直接并发
    for course in independent:
        t = threading.Thread(
            target=snatch_one,
            args=(course, cookie, token, batch_map, course_type_map, None)
        )
        all_threads.append(t)
        t.start()
        time.sleep(0.03)

    # 优先级组：每组一个线程（内部链式执行）
    for gname, gcourses in groups.items():
        t = threading.Thread(
            target=run_group_chain,
            args=(gname, gcourses, cookie, token, batch_map, course_type_map)
        )
        all_threads.append(t)
        t.start()
        time.sleep(0.03)

    try:
        for t in all_threads:
            t.join()
    except KeyboardInterrupt:
        print(f"\n\n[!] 手动中断，等待线程退出...")
        for t in all_threads:
            t.join(timeout=2)

    print(f"\n[{datetime.now()}] 全部线程结束。")


if __name__ == "__main__":
    main()
