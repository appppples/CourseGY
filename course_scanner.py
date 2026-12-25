import requests
import json
import urllib.parse
from datetime import datetime

# ==================== 配置区域 ====================

# 1. 个人信息
STUDENT_CODE = "YOUR_STUDENT_ID"

# 2. 认证信息 (开抢前必须更新！！！从浏览器 DevTools 抓)
MY_COOKIE = 'PASTE_YOUR_COOKIE_HERE'
MY_TOKEN = 'PASTE_YOUR_TOKEN_HERE'

# 3. 查询参数 — 按需要修改
CAMPUS = ""  # 2=番禺校区, 空=全部
ELECTIVE_BATCH_CODE = "PASTE_YOUR_BATCH_CODE_HERE"
TEACHING_CLASS_TYPE = "QXKC"  # QXKC=全校性课程, FANKC=方案内课程, 看你实际选课页面
IS_MAJOR = "1"  # 1=主修

# 开课单位代码 (用逗号分隔，留空查全部)
# 31=信息科学技术学院，其他学院的代码需要你自己抓包看
DEPT_CODES = ""  # 空=查全部学院

# 4. 每页数量 (改成 500 一次拉完)
PAGE_SIZE = 10  # 和浏览器一致，避免服务端截断

# 5. 输出文件
OUTPUT_FILE = "selectable_courses.txt"

# ====================================================

QUERY_URL = "https://jwxk.jnu.edu.cn/xsxkapp/sys/xsxkapp/elective/publicCourse.do"

headers = {
    'accept': 'application/json, text/javascript, */*; q=0.01',
    'accept-language': 'zh-CN,zh;q=0.9',
    'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
    'cookie': MY_COOKIE,
    'origin': 'https://jwxk.jnu.edu.cn',
    'referer': f'https://jwxk.jnu.edu.cn/xsxkapp/sys/xsxkapp/*default/grablessons.do?token={MY_TOKEN}',
    'token': MY_TOKEN,
    'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36',
    'x-requested-with': 'XMLHttpRequest',
}

session = requests.Session()
session.headers.update(headers)


def build_query_setting(page_number=1, page_size=500):
    """构造 querySetting JSON"""
    query_content = ""
    if DEPT_CODES:
        query_content = f"KKDWDM:{DEPT_CODES},"

    setting = {
        "data": {
            "studentCode": STUDENT_CODE,
            "campus": CAMPUS,
            "electiveBatchCode": ELECTIVE_BATCH_CODE,
            "isMajor": IS_MAJOR,
            "teachingClassType": TEACHING_CLASS_TYPE,
            "queryContent": query_content
        },
        "pageSize": str(page_size),
        "pageNumber": str(page_number),
        "order": ""
    }
    return json.dumps(setting, separators=(',', ':'))


def fetch_all_courses():
    """拉取课程列表，自动处理分页"""
    all_courses = []
    page = 0

    while True:
        query_json = build_query_setting(page, PAGE_SIZE)
        # URL-encode: 服务端期望 application/x-www-form-urlencoded
        form_data = {'querySetting': query_json}

        print(f"正在请求第 {page} 页...")

        try:
            resp = session.post(QUERY_URL, data=form_data, timeout=15)
        except Exception as e:
            print(f"请求失败: {e}")
            break

        if resp.status_code != 200:
            print(f"HTTP {resp.status_code}: {resp.text[:300]}")
            break

        try:
            data = resp.json()
        except json.JSONDecodeError:
            print(f"JSON 解析失败: {resp.text[:300]}")
            break

        code = data.get('code')
        msg = data.get('msg', '')
        if code != '1' and code != 1:
            print(f"接口返回错误: code={code}, msg={msg}")
            print(f"完整响应: {json.dumps(data, ensure_ascii=False)[:500]}")
            break

        courses = data.get('dataList', [])
        total = data.get('totalCount', 0)

        all_courses.extend(courses)
        print(f"  本页 {len(courses)} 门，累计 {len(all_courses)}/{total}")

        if len(all_courses) >= total or len(courses) == 0:
            break
        page += 1

    return all_courses


def analyze_courses(courses):
    """按 canSelect 分类"""
    selectable = []
    restricted = []

    for c in courses:
        if c.get('canSelect') == '1':
            selectable.append(c)
        else:
            restricted.append(c)

    return selectable, restricted


def parse_time(course):
    """解析上课时间为可读文本"""
    parts = []
    time_list = course.get('teachingTimeList')
    if time_list is None:
        return '无'
    for t in time_list:
        if t.get('timeType') == '1':  # 正课
            day_map = {'1': '一', '2': '二', '3': '三', '4': '四', '5': '五', '6': '六', '7': '日'}
            day = day_map.get(t.get('dayOfWeek', '?'), '?')
            begin = t.get('beginSection', '?')
            end = t.get('endSection', '?')
            week = t.get('weekName', '?')
            parts.append(f"周{day} {begin}-{end}节({week})")
    return ', '.join(parts) if parts else '无'


def parse_limits(course):
    """解析限制条件"""
    limits = []
    limit_list = course.get('limitKindList')
    if limit_list is None:
        return '无限制'
    for l in limit_list:
        if l.get('code') == '01':  # 班级限制
            limits.append(l.get('limitDesc', ''))
    return ', '.join(limits[:3]) if limits else '无限制'


def format_course(c, index=None):
    """格式化一门课"""
    prefix = f"[{index}] " if index is not None else ""
    name = c.get('courseName', '?')
    teacher = c.get('teacherName', '?')
    cid = c.get('teachingClassID', '?')
    credit = c.get('credit', '?')
    nature = c.get('courseNatureName', '?')
    capacity = c.get('classCapacity', '?')
    selected = c.get('numberOfSelected', '?')
    is_full = "已满" if c.get('isFull') == '1' else "未满"
    campus = c.get('campusName', '?')
    place = c.get('teachingPlace', '?')
    exam = c.get('examTime') or '无'
    ext = c.get('extInfo', '') or ''
    time_str = parse_time(c)
    limit_str = parse_limits(c)

    lines = [
        f"{'='*60}",
        f"{prefix}{name} | {teacher} | {nature} | {credit}学分",
        f"  teachingClassID: {cid}",
        f"  校区: {campus} | 容量: {capacity} | 已选: {selected} | {is_full}",
        f"  时间: {time_str}",
        f"  地点: {place}",
        f"  考试: {exam}",
        f"  限制班级: {limit_str}",
    ]
    if ext:
        lines.append(f"  备注: {ext}")

    return '\n'.join(lines)


def main():
    print(f"[{datetime.now()}] 课程扫描器启动")
    print(f"学号: {STUDENT_CODE}")
    print(f"批次: {ELECTIVE_BATCH_CODE}")
    print(f"课程类型: {TEACHING_CLASS_TYPE}")
    print(f"开课单位: {DEPT_CODES or '全部'}")
    print()

    courses = fetch_all_courses()

    if not courses:
        print("\n[X] 未获取到任何课程数据")
        print("   检查: Cookie/Token 是否过期? 批次号是否正确?")
        return

    selectable, restricted = analyze_courses(courses)

    print(f"\n{'='*60}")
    print(f"总计 {len(courses)} 门课")
    print(f"  [O] 可选 (canSelect=1): {len(selectable)} 门")
    print(f"  [X] 不可选 (canSelect=0): {len(restricted)} 门")
    print()

    # 输出可选课程
    if selectable:
        print(">>> ============ 你可以选的课 ============")
        for i, c in enumerate(selectable, 1):
            print(format_course(c, i))
        # class_id 汇总
        print(f"\n[*] 可直接复制到抢课脚本 COURSE_LIST:")
        print("COURSE_LIST = [")
        for c in selectable:
            cid = c.get('teachingClassID', '?')
            name = c.get('courseName', '?')
            teacher = c.get('teacherName', '?')
            print(f'    {{"name": "{name}-{teacher}", "class_id": "{cid}"}},')
        print("]")
    else:
        print("[-] 没有找到 canSelect=1 的课程。")

    # 如果没找到可选课，也列出不可选的供参考（前 20 门）
    if not selectable and restricted:
        print(f"\n[*] 不可选课程示例（前 20 门，用于排查）:")
        for i, c in enumerate(restricted[:20], 1):
            print(format_course(c, i))

    # 保存到文件
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
        f.write(f"课程扫描结果 - {datetime.now()}\n")
        f.write(f"学号: {STUDENT_CODE}  批次: {ELECTIVE_BATCH_CODE}  类型: {TEACHING_CLASS_TYPE}\n")
        f.write(f"总计 {len(courses)} 门，可选 {len(selectable)} 门\n\n")

        f.write("=== 可选课程 (canSelect=1) ===\n")
        for i, c in enumerate(selectable, 1):
            f.write(format_course(c, i) + '\n\n')

        f.write("\n=== class_id 汇总 ===\n")
        for c in selectable:
            f.write(f'{{"name": "{c.get("courseName","?")}-{c.get("teacherName","?")}", "class_id": "{c.get("teachingClassID","?")}"}},\n')

        f.write(f"\n=== 不可选课程 (canSelect=0) 共 {len(restricted)} 门 ===\n")
        for i, c in enumerate(restricted, 1):
            f.write(format_course(c, i) + '\n\n')

    print(f"\n[*] 结果已保存到: {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
