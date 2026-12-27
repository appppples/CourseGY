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
   - 每个课程组可设为「优先抢」或「随后选」。随后课可与优先课同时开始、等全部优先课处理完、处理完或经过指定秒数时开始。
   - 默认采用「处理完或经过 3 秒，以先到者为准」。处理完指官方确认成功或备选用尽，各组仍遵守自己的批次开抢时间，没有优先课时立即启动。
   - 每课按固定间隔发起 `volunteer.do`，旧请求未返回仍可继续发起新请求。每课发包间隔默认 100ms，请求超时默认 2 秒，秒数输入仅在第三种启动方式下显示。
   - 官方课表按批次在后台核验，不阻塞其他课程。入队后暂停该课重复提交，查表缺失会重试当前班。明确满员或条件不符才按 P1/P2/P3 切换。429 仅暂停受影响课程 1 秒。
   - 使用一个可复用的 HTTP Session，不设固定课程窗口和固定在途名额。发包间隔与完整请求超时约束在途数量。停止任务会清理本地请求，但无法撤销学校服务器已经收到的请求。
   - 全局单实例互斥锁防止多个工作台页面重复启动实操。已有版本的设置在首次打开时迁移，旧的通选延后映射到「随后选」，提交参数采用新默认值。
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
- `python -m unittest -v test_live_engine.py`
- `node --test test_scheduler.mjs`
- `node --test test_snatch.mjs`
- `node test_ui.cjs http://127.0.0.1:8765/`（需要 Playwright 和 Edge，测试全程使用本地 Mock 状态）

前端运行无需 Node 打包。图标使用 Lucide 0.468.0，许可见 `web/LICENSE-lucide.txt`。
