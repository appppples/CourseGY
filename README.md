# CourseGY · 暨南大学可视化排课与抢课工作台

> 一款面向暨南大学新选课系统（`jwxk.jnu.edu.cn`）的 **Material 3 Expressive 桌面端选课工作台**。  
> 集 **浏览器 CDP 自动抓 Token（含 HttpOnly Cookie）**、**可视化周课表排课**、**毫秒级智能排课引擎**、**单账号异步队列实操抢课**、**轻量余量雷达捡漏** 与 **课表导出（PNG / `.ics` 日历）** 于一体。

---

## 界面预览

### 1. 排课规划台（按课程整合分组 + 6 维排序 + 多批次同屏排课）
![排课规划台](docs/screenshots/planner.png)

### 2. 丝滑悬浮预览（独立浮层 · 聚焦降噪 · 替换前后一目了然）
![悬浮替换预览](docs/screenshots/hover-preview.png)

### 3. 智能排课引擎（Bitmask 毫秒级回溯求解 + 自动生成 P2/P3 无冲突备选链）
![智能排课引擎](docs/screenshots/smart-scheduler.png)

### 4. 抢课指挥室（6 项网络全面自检 + 实操 + 官方课表终验）
![抢课指挥室](docs/screenshots/command-room.png)

### 5. 设置与动态主题（4 套 M3 动态配色 · 浅/深色切换 · 强制防误退护栏）
![设置页](docs/screenshots/settings.png)

<details>
<summary>点击查看深色模式截图</summary>

![深色模式](docs/screenshots/dark-mode.png)

</details>

---

## 核心特性

### 1. 免手动复制 cURL：CDP 自动认证与三级自救
- **一键唤起调试浏览器**：内置独立配置目录（`.browser_profile`）的 Chromium CDP (`127.0.0.1:9222`) 启动器，不干扰你日常使用的浏览器。
- **自动提取完整凭据**：扫码/账号登录教务系统后，2 秒内自动捕获完整 Cookie（包含 `HttpOnly` 的 `JSESSIONID` / `CASTGC` / `MOD_AMP_AUTH` 等）、`token`、学号、校区与可选批次。
- **302 自动热续签 & cURL 兜底**：中途会话失效自动从 CDP 重抓或刷新续签；同时保留「粘贴 / 刷新 `curl_input.txt`」应急入口。

### 2. 桌面高密度可视化排课台
- **按课整合 & 多维排序**：同一门课下的所有教学班自动聚合为折叠卡片，支持按默认、课名、余量、学分、上课时间、热度排序，并支持「按课整合 / 平铺列表」自由切换。
- **周次级精确冲突检测**：精确解析单双周、不连续周次、多时段及周末课，基于周次×星期×节次位掩码判重，同时支持期末考试时间（`examTime`）撞考检测与 22 学分上限校验。
- **点课表空格反查**：点击周课表任意空白节次，左栏自动筛出匹配该时段且与当前课表零冲突的通选/体育/全校课程。
- **多批次统一排课**：专业课正选、通选课预选、体育课、官方已选画在同一张课表上统一算学分与冲突，提交时各自走真实 `batch_code` 与 `teachingClassType`。
- **多套方案管理 & 备选链冲突透视**：支持保存多套课表方案对比，并提前检查 P2/P3 备选老师是否会与当前课表连锁冲突。

### 3. 毫秒级智能排课引擎
- 勾选必选课 + 可选体育/通选槽 + 老师星标/避雷 + `5×3` 禁排时段锁（如周五下午禁排）。
- 可调软偏好权重（少早八、少晚课、凑整天/半天空闲、减少连堂、优先星标老师），通过 Bitmask + 回溯剪枝在毫秒级搜出 Top 3 最优解，并一键自动生成零冲突的 `P2 / P3` 备选链。

### 4. 适配金智教务队列的实操抢课引擎
- 每组课程设置「优先抢」或「随后选」，同组保留 P1/P2/P3 备选顺序。随后课可选择与优先课同时开始、等待全部优先课处理完、处理完或达到指定秒数时开始。
- 默认采用「处理完或达到 3 秒，以先到者为准」。处理完指官方确认成功或备选用尽，每组仍遵守自己的批次开抢时间，没有优先课时立即启动。
- 每课按固定间隔发起 `volunteer.do`，旧请求未返回仍可启动新请求。每课发包间隔默认 100ms，请求超时默认 2 秒。
- 官方课表按批次独立后台核验，入队后暂停该课重复提交。查表暂时缺失会重新尝试当前班，明确满员或条件不符才切备选。捡漏模式满员继续当前班。
- 保留服务器对时、40 秒自动保活、开抢前连接预热，以及单实例实操保护。网络异常继续按节奏提交，HTTP 429 暂停受影响课程 1 秒。
- **6 项网络全面自检**：一键检测 DNS/HTTPS 连通性与本机代理、CDP 端口、Cookie/Token 存活、教务服务器对时 RTT、队列探针 `studentstatus.do` 与课程目录状态。
- **安全护栏**：实操启动前强制弹出二次确认，**全系统严禁自动退课（绝不调用退课接口）**。

### 5. 云端余量雷达（捡漏模式） & 课表导出
- 认证后自动直连教务轻量接口 `teachingclass/capacity.do` 低频带随机抖动巡航（不占提交锁），发现余量 `0 → >0` 立即桌面通知 + 提示音，可选自动实操秒抢。
- 支持一键导出高清课表 **PNG 图片**、标准 **`.ics` 手机日历**（按每门课真实周次生成全学期日程）与方案 **JSON**（方便分享复用）。

---

## 快速开始

### 环境要求
- Python 3.10+（推荐 Python 3.11 ~ 3.13）
- Windows 下安装有 Chrome / Cent Browser / Microsoft Edge 任意一款 Chromium 内核浏览器

### 1. 安装依赖

```bash
git clone git@github.com:appppples/CourseGY.git
cd CourseGY
pip install -r requirements.txt
```

### 2. 启动桌面工作台

Windows 直接双击根目录下的 **`启动选课工作台.bat`**，或在终端运行：

```bash
python workbench_server.py
```

启动后会自动以**独立桌面 App 窗口**（无浏览器地址栏）打开工作台。

### 3. 首次使用 4 步走

1. **自动登录认证**：可先到「设置」保存教务账号，密码由 Windows 凭据管理器保管；点击顶栏右上角认证状态胶囊 → **「一键唤起调试浏览器」** → 手动完成滑块，工作台会填入已保存的账号密码并继续登录。也可以不保存账号密码，直接在浏览器里手动输入并登录。认证成功后工作台自动抓取 Cookie 与 Token。
2. **云端抓取本学期课程**：点击课程库顶部「云端抓课」图标，拉取本学期全部可选批次课程（想搜体育或跨院选修课可直接输入关键字云端搜全校课 `QXKC`）。
3. **规划课表与抢课队列**：在左栏挑课或使用底部智能排课，在右栏为课程组选择「优先抢」或「随后选」，并调整 P1/P2/P3 备选链。
4. **体检与实操**：切到左侧 **「指挥室」** → 先点 **「网络全面自检」** 确认连接状态 → 开抢前 5~15 分钟点 **「🚀 实操倒计时待命」** 即可。离线彩排仍可通过命令行 `python snatcher.py --dry-run` 运行。

---

## 命令行工具（可选）

除桌面 GUI 外，仓库也保留了独立的命令行工具链：

```bash
# 扫描所有可选批次课程并生成 courses_catalog.json 与 selectable_courses.txt
python scanner.py

# 按关键字搜索全校课（自动合并进目录）
python scanner.py --keyword 体育

# 命令行彩排 / 正式抢课
python snatcher.py --dry-run
python snatcher.py
```

---

## 项目结构

```text
CourseGY/
├── workbench_server.py      # 本地 aiohttp + WebSocket 桌面服务（CDP / 云端扫课 / 自检 / 实操引擎）
├── live_engine.py           # GUI 独立持续提交与后台官方核验
├── jnu_auth.py              # CDP 自动抓 Cookie(含HttpOnly)+Token、cURL 解析、服务器对时与保活
├── scanner.py               # 教务多批次全能课程扫描器
├── snatcher.py              # 命令行版异步队列抢课引擎
├── courses_config.py        # 命令行版参考课程配置
├── 启动选课工作台.bat        # Windows 一键独立桌面窗口启动脚本
├── 打开调试浏览器.bat        # 独立拉起 CDP 9222 调试浏览器脚本
├── web/                     # Material 3 Expressive 前端应用（零构建，原生 ES Modules）
│   ├── index.html
│   ├── styles.css           # M3 Expressive 设计令牌、动态换色与微动效
│   ├── app.js               # 状态管理、WebSocket 实时同步与丝滑预览浮层
│   ├── snatch.js            # 提交参数与旧设置迁移
│   ├── views.js             # 排课台 / 智能排课 / 指挥室 / 捡漏雷达 / 设置页视图
│   ├── scheduler.js         # 周次位掩码冲突引擎与 Bitmask 智能排课求解器
│   ├── timetable.js         # 周课表布局与独立预览图层
│   └── exporter.js          # 高清 PNG 课表与 RFC 5545 .ics 日历导出
├── test_workbench.py        # 后端 API 与 WebSocket 单元测试
├── test_scheduler.mjs       # 排课算法、周次碰撞与 .ics 导出单元测试
├── curl_input.example.txt   # cURL 兜底格式示例
└── docs/screenshots/        # 脱敏界面预览截图
```

---

## 运行测试

```bash
# 后端单元测试（无真实选课请求）
python -m unittest test_workbench.py test_live_engine.py

# 前端排课算法、周次碰撞与日历导出测试（需要 Node.js 18+）
node --test test_scheduler.mjs test_snatch.mjs
```

---

## 隐私保护与免责声明

- 本仓库已通过 `.gitignore` 严格隔离所有个人数据文件（`curl_input.txt`、`courses_catalog.json`、`workbench_state.json`、`.browser_profile/`、`snatch.log` 等），所有认证凭据仅保留在你的本机，不会上传至任何第三方服务器。
- 本项目仅供个人学习交流与辅助规划课表使用，请遵守学校教务系统使用规范，合理控制请求频率，切勿用于恶意并发攻击或商业用途。使用本项目产生的任何后果由使用者自行承担。
