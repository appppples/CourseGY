# CourseGY · 暨大选课工作台（桌面本地版）

在本目录双击「启动选课工作台.bat」，或在终端运行 `python workbench_server.py`。
默认监听 `127.0.0.1:8765`（端口被占用时自动顺延），以 Cent Browser / Chrome / Edge
独立 App 窗口启动，桌面窗口配置保存在 `.ui_app_profile`。仅启动后端服务可运行：
`python workbench_server.py --no-window`。

## 核心能力与安全红线

1. **CDP 自动认证与 cURL 兜底**：
   - 可一键唤起带 `--remote-debugging-port=9222` 的独立调试浏览器（配置目录 `.browser_profile`），
     扫码/账号登录后自动提取完整 Cookie（含 HttpOnly）与 Token，支持掉线自动续签。
   - 严格合规：绝不尝试自动拖动、破解或绕过任何滑块/人机验证码；遇到验证码必须由人工完成。
   - 同时保留「粘贴 / 刷新 cURL」入口，兼容 Chrome / Edge / Cent Browser 与 Windows `cmd` / `curl.exe` 格式。
2. **可视化排课与智能排课**：
   - 支持按课程聚合、多维排序、点空格反查、周次级位掩码冲突与撞考检测、22 学分上限校验。
   - 智能排课支持必选课、体育/通选槽、教师星标/屏蔽、禁排时段锁与 P2/P3 无冲突备选链。
   - 支持导出高清课表 PNG、标准 `.ics` 手机日历与方案 JSON；状态保存在 `workbench_state.json`。
3. **抢课指挥室（Dry-Run 彩排 & 实操双模）**：
   - 支持 6 项网络全面自检、独立「校准教务时间」（顶栏时钟 / 指挥室 / 设置页均可一键触发）、
     Dry-Run 离线彩排、实操倒计时待命与立即开抢。
   - 实操引擎对接金智教务 `volunteer.do` -> `studentstatus.do` 两阶段异步队列确认，按批次独立维护开闸探路状态，
     并具备全局单实例互斥锁保护。
   - **强制安全护栏**：所有选课请求固定 `operationType="1"`，全系统严禁自动退课（绝不调用任何退课接口）。
4. **云端余量雷达（捡漏）**：
   - 认证后自动直连 `teachingclass/capacity.do` 低频限流巡航，发现余量由 0 转正时桌面通知与响铃，
     巡航中勾选自动秒抢可按队列依次提交。

## 命令行独立工具

- `python scanner.py`：扫描全部可选批次并原子写入 `courses_catalog.json` 与 `selectable_courses.txt`
- `python scanner.py --keyword 体育`：按关键字搜索全校课并安全合并进目录
- `python snatcher.py --dry-run`：命令行完整彩排演练（不真实提交）
- `python snatcher.py` / `python snatcher.py --now` / `python snatcher.py --mode leak --now`：命令行正式抢课 / 捡漏

## 回归测试（纯本地 Mock，不向教务系统发真实选课请求）

- `python -m unittest -v test_workbench.py`
- `node --test test_scheduler.mjs`
- `node test_ui.cjs http://127.0.0.1:8765/`（需要 Playwright 和 Edge，测试全程使用本地 Mock 状态）

前端运行无需 Node 打包。图标使用 Lucide 0.468.0，许可见 `web/LICENSE-lucide.txt`。
