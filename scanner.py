"""
暨大选课全能扫描器 (scanner.py)
特点：
1. 自动通过浏览器 CDP（或 curl_input.txt 兜底）获取 Cookie / Token / 学号 / 校区，彻底免手动粘贴！
2. 自动拉取当前可选的所有批次（如：专业课正选、通选课预选），正确展开 tcList 嵌套教学班。
3. 同时生成：
   - courses_catalog.json   : 结构化课程目录（snatcher.py 会自动读取它来精准填充 batch_code 和 teachingClassType！）
   - selectable_courses.txt : 排版清晰的课程清单 + 可直接复制进 courses_config.py 的模板

用法：
  python scanner.py                  # 扫描所有可选批次的常规课程（推荐/方案内/通选）
  python scanner.py --include-qxkc   # 额外扫描全校课程 QXKC（数量较多，默认只扫本专业/本校区）
  python scanner.py --keyword 体育   # 按关键字快速搜索全校课程（含体育、跨院课）
"""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import requests

from jnu_auth import (
    BASE_URL,
    AuthContext,
    get_selectable_batches,
    get_valid_auth,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CATALOG_FILE = os.path.join(BASE_DIR, "courses_catalog.json")
TEXT_OUT_FILE = os.path.join(BASE_DIR, "selectable_courses.txt")


def _parse_time_str(item: Dict[str, Any]) -> str:
    tp = (item.get("teachingPlace") or "").strip()
    if tp:
        return tp
    time_list = item.get("teachingTimeList") or []
    parts = []
    day_map = {"1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六", "7": "日"}
    for t in time_list:
        day = day_map.get(str(t.get("dayOfWeek", "")), "?")
        b = str(t.get("beginSection") or "?")
        e = str(t.get("endSection") or b)
        w = str(t.get("weekName") or "").strip()
        if w and "周" not in w:
            w = f"{w}周"
        sec = f"第{b}节-第{e}节" if b != e else f"第{b}节"
        room = str(t.get("teachingPlace") or t.get("placeName") or "").strip()
        prefix = f"{w} " if w else ""
        suffix = f" {room}" if room else ""
        parts.append(f"{prefix}星期{day} {sec}{suffix}".strip())
    return ", ".join(parts) if parts else "未安排"


def _flatten_course_item(
    raw_item: Dict[str, Any],
    batch: Dict[str, Any],
    teaching_class_type: str,
) -> List[Dict[str, Any]]:
    """统一展开嵌套 tcList（FANKC/TJKC）与扁平结构（XGXK/QXKC）。"""
    tc_list = raw_item.get("tcList")
    results: List[Dict[str, Any]] = []

    if isinstance(tc_list, list) and len(tc_list) > 0:
        for tc in tc_list:
            cid = str(tc.get("teachingClassID") or "")
            if not cid:
                continue
            results.append({
                "class_id": cid,
                "course_name": raw_item.get("courseName") or tc.get("courseName") or "?",
                "course_number": raw_item.get("courseNumber") or tc.get("courseNumber") or "",
                "teacher": tc.get("teacherName") or "未安排",
                "credit": str(raw_item.get("credit") or tc.get("credit") or "?"),
                "nature": raw_item.get("courseNatureName") or tc.get("courseNatureName") or "",
                "department": raw_item.get("departmentName") or tc.get("departmentName") or "",
                "campus": str(tc.get("campus") or ""),
                "campus_name": tc.get("campusName") or "",
                "capacity": tc.get("classCapacity"),
                "selected": tc.get("numberOfSelected"),
                "is_full": str(tc.get("isFull") or "0") == "1",
                "is_conflict": str(tc.get("isConflict") or "0") == "1",
                "can_select": str(tc.get("canSelect") if tc.get("canSelect") is not None else "1"),
                "has_test": str(tc.get("hasTest") or "0") == "1",
                "time_place": _parse_time_str(tc),
                "exam_time": tc.get("examTime") or "",
                "ext_info": tc.get("extInfo") or "",
                "batch_code": batch["code"],
                "batch_name": batch["name"],
                "batch_type": str(batch.get("typeCode") or "02"),
                "batch_begin_time": batch.get("beginTime") or "",
                "teaching_class_type": teaching_class_type,
            })
    else:
        cid = str(raw_item.get("teachingClassID") or "")
        if cid:
            results.append({
                "class_id": cid,
                "course_name": raw_item.get("courseName") or "?",
                "course_number": raw_item.get("courseNumber") or "",
                "teacher": raw_item.get("teacherName") or "未安排",
                "credit": str(raw_item.get("credit") or "?"),
                "nature": raw_item.get("courseNatureName") or raw_item.get("publicCourseTypeName") or "",
                "department": raw_item.get("departmentName") or "",
                "campus": str(raw_item.get("campus") or ""),
                "campus_name": raw_item.get("campusName") or "",
                "capacity": raw_item.get("classCapacity"),
                "selected": raw_item.get("numberOfSelected"),
                "is_full": str(raw_item.get("isFull") or "0") == "1",
                "is_conflict": str(raw_item.get("isConflict") or "0") == "1",
                "can_select": str(raw_item.get("canSelect") if raw_item.get("canSelect") is not None else "1"),
                "has_test": str(raw_item.get("hasTest") or "0") == "1",
                "time_place": _parse_time_str(raw_item),
                "exam_time": raw_item.get("examTime") or "",
                "ext_info": raw_item.get("extInfo") or "",
                "batch_code": batch["code"],
                "batch_name": batch["name"],
                "batch_type": str(batch.get("typeCode") or "02"),
                "batch_begin_time": batch.get("beginTime") or "",
                "teaching_class_type": teaching_class_type,
            })
    return results


def fetch_category(
    session: requests.Session,
    auth: AuthContext,
    batch: Dict[str, Any],
    endpoint: str,
    teaching_class_type: str,
    query_content: str = "",
    campus_filter: Optional[str] = None,
    page_size: int = 100,
    max_pages: int = 50,
) -> List[Dict[str, Any]]:
    url = f"{BASE_URL}/elective/{endpoint}"
    collected: List[Dict[str, Any]] = []
    page = 0
    seen_total = None

    while page < max_pages:
        qs = {
            "data": {
                "studentCode": auth.student_code,
                "campus": auth.campus if campus_filter is None else campus_filter,
                "electiveBatchCode": batch["code"],
                "isMajor": "1",
                "teachingClassType": teaching_class_type,
                "checkConflict": "2",
                "checkCapacity": "2",
                "queryContent": query_content,
            },
            "pageSize": str(page_size),
            "pageNumber": str(page),
            "order": "",
        }
        try:
            resp = session.post(url, data={"querySetting": json.dumps(qs, separators=(",", ":"))}, timeout=15, allow_redirects=False)
        except Exception as exc:
            raise RuntimeError(f"{endpoint} ({teaching_class_type}) 第 {page + 1} 页请求失败: {exc}") from exc
        if resp.status_code in (301, 302, 303, 307, 308, 401, 403):
            raise RuntimeError(f"{endpoint} ({teaching_class_type}) 登录态失效 (HTTP {resp.status_code})")
        if resp.status_code != 200:
            raise RuntimeError(f"{endpoint} ({teaching_class_type}) 第 {page + 1} 页 HTTP {resp.status_code}")
        try:
            j = resp.json()
        except Exception as exc:
            raise RuntimeError(f"{endpoint} ({teaching_class_type}) 第 {page + 1} 页非 JSON 响应，可能登录过期") from exc
        if str(j.get("code")) != "1":
            raise RuntimeError(f"{endpoint} ({teaching_class_type}) 第 {page + 1} 页异常 code={j.get('code')} msg={j.get('msg')}")

        data_list = j.get("dataList") or []
        total = int(j.get("totalCount") or 0)
        seen_total = total
        for raw_item in data_list:
            collected.extend(_flatten_course_item(raw_item, batch, teaching_class_type))

        if len(data_list) == 0 or (page + 1) * page_size >= total:
            break
        page += 1
        time.sleep(0.08)

    if seen_total is not None and seen_total > 0:
        print(f"    - {teaching_class_type:<6} ({endpoint}): 拉取 {seen_total} 条记录 -> {len(collected)} 个教学班")
    return collected


def _load_state_referenced_ids(state_path: Optional[str]) -> set[str]:
    """读取 workbench_state.json 中方案、官方已选、雷达引用的全部 class_id。"""
    refs: set[str] = set()
    if not state_path or not os.path.exists(state_path):
        return refs
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict):
            return refs
        for cid in st.get("fixed") or []:
            if isinstance(cid, str) and cid:
                refs.add(cid)
        for cid in st.get("radar") or []:
            if isinstance(cid, str) and cid:
                refs.add(cid)
        for plan in st.get("plans") or []:
            if not isinstance(plan, dict):
                continue
            for g in plan.get("groups") or []:
                if isinstance(g, list):
                    for cid in g:
                        if isinstance(cid, str) and cid:
                            refs.add(cid)
    except Exception:
        pass
    return refs


def _merge_course_preserving_type(old_c: Optional[Dict[str, Any]], new_c: Dict[str, Any]) -> Dict[str, Any]:
    """合并课程时保护已有真实类型（FANKC/TJKC/XGXK/TYKC），防止被 QXKC 降级覆盖。"""
    merged = dict(new_c)
    if old_c:
        old_type = str(old_c.get("teaching_class_type") or "")
        new_type = str(new_c.get("teaching_class_type") or "")
        if new_type == "QXKC" and old_type and old_type != "QXKC":
            merged["teaching_class_type"] = old_type
    return merged


def _atomic_write_text(path: str, content: str) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, path)


def scan_all(
    source: str = "auto",
    cdp_port: int = 9222,
    include_qxkc: bool = False,
    keyword: str = "",
    all_campus: bool = False,
    auth: Optional[AuthContext] = None,
    student_data: Optional[Dict[str, Any]] = None,
    catalog_path: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    if auth is None or student_data is None:
        auth, student_data = get_valid_auth(source=source, cdp_port=cdp_port, fallback_student_code="")
    batches = get_selectable_batches(student_data)
    if not batches:
        print("[!] 当前没有 canSelect=1 的可选批次。")
        return {}, []

    target_catalog = catalog_path or CATALOG_FILE
    target_state = state_path or os.path.join(BASE_DIR, "workbench_state.json")

    print(f"\n[*] 学生: {auth.student_name} | 校区: {student_data.get('campusName')}({auth.campus}) | 学院: {student_data.get('collegeName')}")
    print(f"[*] 检测到 {len(batches)} 个可选批次:")
    for i, b in enumerate(batches, 1):
        print(f"    [{i}] {b['name']} ({b['typeName']}) | 开抢: {b['beginTime']} ~ {b['endTime']} | code={b['code']}")

    session = requests.Session()
    catalog: Dict[str, Dict[str, Any]] = {}
    ordered_courses: List[Dict[str, Any]] = []
    scanned_types: set[str] = set()

    for b in batches:
        print(f"\n[*] 正在扫描批次: {b['name']} ({b['typeName']})")
        session.headers.clear()
        session.headers.update(auth.build_headers(str(b.get("typeCode") or "02")))

        tasks: List[Tuple[str, str]] = []
        if keyword:
            # 关键字精准搜索模式：完整覆盖 FANKC/TJKC/XGXK/TYKC/QXKC，且高优先级类型在前避免被 QXKC 覆盖
            if str(b.get("displayFANKC")) == "1":
                tasks.append(("programCourse.do", "FANKC"))
            if str(b.get("displayTJKC")) == "1":
                tasks.append(("recommendedCourse.do", "TJKC"))
            if str(b.get("displayXGXK")) == "1":
                tasks.append(("publicCourse.do", "XGXK"))
            if str(b.get("displayTYKC")) == "1":
                tasks.append(("publicCourse.do", "TYKC"))
            if str(b.get("displayALLKC")) == "1":
                tasks.append(("publicCourse.do", "QXKC"))
        else:
            if str(b.get("displayFANKC")) == "1":
                tasks.append(("programCourse.do", "FANKC"))
            if str(b.get("displayTJKC")) == "1":
                tasks.append(("recommendedCourse.do", "TJKC"))
            if str(b.get("displayXGXK")) == "1":
                tasks.append(("publicCourse.do", "XGXK"))
            if str(b.get("displayTYKC")) == "1":
                tasks.append(("publicCourse.do", "TYKC"))
            if include_qxkc and str(b.get("displayALLKC")) == "1":
                tasks.append(("publicCourse.do", "QXKC"))

        seen_in_batch = set()
        for ep, tct in tasks:
            scanned_types.add(tct)
            # FANKC/TJKC/XGXK/TYKC 优先级高于 QXKC，避免覆盖真实类型
            qc = f"Y,{keyword}" if (keyword and tct in ("XGXK", "QXKC", "TYKC")) else keyword
            campus_arg = "" if all_campus else auth.campus
            items = fetch_category(
                session=session,
                auth=auth,
                batch=b,
                endpoint=ep,
                teaching_class_type=tct,
                query_content=qc,
                campus_filter=campus_arg,
            )
            for c in items:
                key = (b["code"], c["class_id"])
                if key in seen_in_batch:
                    continue
                seen_in_batch.add(key)
                ordered_courses.append(c)
                # 写入 catalog（若同一 class_id 已存在，保留 FANKC/TJKC/XGXK/TYKC 优先于 QXKC）
                existing = catalog.get(c["class_id"])
                if existing is None or existing.get("teaching_class_type") == "QXKC":
                    catalog[c["class_id"]] = _merge_course_preserving_type(existing, c)

    # 读取旧目录用于合并保护（防止覆盖历史方案引用或未扫描类型的课程，并防止 QXKC 降级覆盖）
    old_courses: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(target_catalog):
        try:
            with open(target_catalog, "r", encoding="utf-8") as f:
                old_payload = json.load(f)
            if isinstance(old_payload, dict) and isinstance(old_payload.get("courses"), dict):
                old_courses = old_payload["courses"]
        except Exception:
            old_courses = {}

    if keyword:
        merged: Dict[str, Dict[str, Any]] = dict(old_courses)
        for cid, c in catalog.items():
            merged[cid] = _merge_course_preserving_type(old_courses.get(cid), c)
        catalog_to_save = merged
    else:
        referenced_ids = _load_state_referenced_ids(target_state)
        merged = {}
        # 1. 先写入本次抓到的最新课程（保护非 QXKC 类型不被降级）
        for cid, c in catalog.items():
            merged[cid] = _merge_course_preserving_type(old_courses.get(cid), c)
        # 2. 保留旧目录中被当前工作台状态引用、或属于本次未扫描类型（如历史搜索的 QXKC/TYKC）的课程
        for cid, old_c in old_courses.items():
            if cid in merged:
                continue
            old_tct = str(old_c.get("teaching_class_type") or "")
            if cid in referenced_ids or (old_tct and old_tct not in scanned_types):
                merged[cid] = old_c
        catalog_to_save = merged

    # 保存结构化 JSON（原子写盘，避免中途损坏覆盖旧文件）
    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "student": {
            "code": auth.student_code,
            "name": auth.student_name,
            "campus": auth.campus,
            "campus_name": student_data.get("campusName", ""),
            "college": student_data.get("collegeName", ""),
        },
        "batches": [
            {
                "code": b["code"],
                "name": b["name"],
                "type_code": str(b.get("typeCode") or "02"),
                "type_name": b.get("typeName") or "",
                "begin_time": b.get("beginTime") or "",
                "end_time": b.get("endTime") or "",
            }
            for b in batches
        ],
        "courses": catalog_to_save,
    }
    _atomic_write_text(target_catalog, json.dumps(payload, ensure_ascii=False, indent=2))

    if keyword:
        print(f"\n[*] 关键字「{keyword}」命中 {len(ordered_courses)} 个教学班（已自动合并写入 {os.path.basename(target_catalog)}）：")
        for idx, c in enumerate(ordered_courses, 1):
            print(
                f"  [{idx:02d}] {c['course_name']} | {c['teacher']} | {c['teaching_class_type']} | "
                f"cid={c['class_id']} | {c['selected']}/{c['capacity']} | {c['time_place']}"
            )
        return catalog, ordered_courses

    # 仅在写入默认主目录时同步生成人类易读文本清单（原子写盘）
    if catalog_path is None:
        lines: List[str] = [
            f"暨大选课扫描结果 - {payload['updated_at']}",
            f"校区: {student_data.get('campusName')}({auth.campus})",
            f"总计教学班: {len(ordered_courses)} 个（去重 class_id: {len(catalog)} 个，目录保留总计: {len(catalog_to_save)} 个）",
            "",
        ]

        for b in batches:
            b_courses = [c for c in ordered_courses if c["batch_code"] == b["code"]]
            lines.append("=" * 72)
            lines.append(f"【批次】{b['name']} ({b['typeName']}) | 开抢: {b['beginTime']}")
            lines.append(f"       batch_code = {b['code']} | 共 {len(b_courses)} 个教学班")
            lines.append("=" * 72)
            for idx, c in enumerate(b_courses, 1):
                full_tag = "[满]" if c["is_full"] else "[余]"
                conflict_tag = " [冲突]" if c["is_conflict"] else ""
                test_tag = " [含实验]" if c["has_test"] else ""
                sel_tag = "" if c["can_select"] == "1" else " [不可选]"
                lines.append(
                    f"[{idx:03d}] {c['course_name']} | {c['teacher']} | {c['credit']}学分 | {c['nature']} | "
                    f"类型={c['teaching_class_type']} {full_tag}({c['selected']}/{c['capacity']}){conflict_tag}{test_tag}{sel_tag}"
                )
                lines.append(f"      class_id: {c['class_id']} | 时间地点: {c['time_place']}")
                if c["ext_info"]:
                    lines.append(f"      备注: {c['ext_info']}")

            lines.append("\n--- 可直接复制到 courses_config.py 的模板 ---")
            for c in b_courses:
                if c["can_select"] != "1":
                    continue
                extra = ', "choose_volunteer": "1"' if b.get("typeCode") == "01" else ""
                lines.append(
                    f'    {{"name": "{c["course_name"]}-{c["teacher"]}", "class_id": "{c["class_id"]}"{extra}}},  '
                    f'# {c["teaching_class_type"]} | {c["time_place"]}'
                )
            lines.append("")

        _atomic_write_text(TEXT_OUT_FILE, "\n".join(lines))

    print(f"\n[+] 扫描完成！共获取 {len(catalog)} 个教学班（目录总计 {len(catalog_to_save)} 个）。")
    print(f"    结构化目录（抢课脚本自动读取）: {target_catalog}")
    if catalog_path is None:
        print(f"    可读课程清单（挑课看这里）    : {TEXT_OUT_FILE}")
    return catalog, ordered_courses


def main():
    parser = argparse.ArgumentParser(description="暨大选课全能扫描器")
    parser.add_argument("--source", choices=["auto", "cdp", "curl"], default="auto", help="认证来源（默认 auto：优先浏览器 CDP）")
    parser.add_argument("--port", type=int, default=9222, help="浏览器 CDP 调试端口（默认 9222）")
    parser.add_argument("--include-qxkc", action="store_true", help="同时扫描全校课程 QXKC（含跨院/体育等，耗时略长）")
    parser.add_argument("--keyword", default="", help="按关键字搜索课程（如 --keyword 体育）")
    parser.add_argument("--all-campus", action="store_true", help="不限校区，扫描全部校区课程")
    args = parser.parse_args()

    scan_all(
        source=args.source,
        cdp_port=args.port,
        include_qxkc=args.include_qxkc,
        keyword=args.keyword,
        all_campus=args.all_campus,
    )


if __name__ == "__main__":
    main()
