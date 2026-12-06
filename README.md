# 🎬 电影排片 / 预售自动监控（GitHub Actions 云端免费版）

默认已配置监控 **上海 MOViE MOViE 影城（前滩太古里店）** 的 **《复仇者联盟5》（Avengers: Doomsday）**：
- **全量监控开票**：只要影院放出任意排片/预售立即通知；
- **4 个重点时段置顶强提醒**：
  - `2026-12-16` 晚 19:00 之后
  - `2026-12-17` 晚 19:00 之后
  - `2026-12-18` 晚 19:00 之后
  - `2026-12-19` 下午 13:00 ~ 20:00

同时支持自由修改或扩展监控任意影院、任意电影与时段。

## ✨ 核心特性

- **24 小时免费云端运行**：基于 GitHub Actions 定时巡检，关电脑也能自动盯票，零第三方依赖（纯 Python 标准库，单次运行仅需几秒）。
- **精确去重 & 增量提醒**：基于猫眼每场次唯一 `seqNo` 去重，首次开预售立即推送；后续如果影院补放 **IMAX** 或新日期场次，会只推送新增场次，绝不重复刷屏。
- **一键测试通道**：支持手动发送测试推送（同时实时校验猫眼数据源是否连通）。
- **多渠道手机弹窗推送**：支持同时配置一个或多个推送通道：
  - **Bark**（iOS 强烈推荐：支持响铃、`timeSensitive` 时效性弹窗突破专注模式、点击弹窗直达猫眼选座页）
  - **飞书自定义机器人**（支持加签，发送交互卡片 + 「立即前往猫眼购票」按钮）
  - **企业微信群机器人**（Markdown 消息）
  - **钉钉群机器人**（支持加签，Markdown 消息）
  - **Server酱 / Server酱³**（微信推送）
  - **PushPlus**（微信推送）
  - **Ntfy**（iOS / Android 免费开源推送，点击直达购票链接）
  - **SMTP 邮件**（可选：QQ / 163 / Gmail）
- **异常自动告警**：若云端接口连续失败达到阈值（默认 6 次），自动推送一次告警通知。

---

## 🚀 3 分钟上线部署（GitHub Actions）

### 第 1 步：上传项目到 GitHub 仓库

在 GitHub 新建一个仓库（例如 `movie-showtime-monitor`），将本目录代码推送上去：

```bash
cd /Users/laidexin/.gemini/antigravity/scratch/movie-showtime-monitor
git init
git add .
git commit -m "init: movie showtime monitor"
git branch -M main
git remote add origin https://github.com/<你的用户名>/movie-showtime-monitor.git
git push -u origin main
```

> **公开仓库（强烈推荐 / 必须）说明**：
> - 当前已配置为**每分钟 1 次监听**（GitHub Actions 官方最短 cron 为 5 分钟，工作流通过「每 5 分钟触发 + 任务内每 60 秒轮询约 4.5 分钟」实现每分钟巡检）。
> - **请务必建公开仓库**：公开仓库的 GitHub Actions **完全免费且不限时长**，所有推送密钥均存在 GitHub Secrets 中不会泄露。
> - **私有仓库注意**：每分钟持续监听每天会消耗约 1,440 分钟额度，私有仓库免费额度（2,000 分钟/月）约 1 天多就会用完；如果一定要私有仓库，请去掉 `.github/workflows/monitor.yml` 中的 `--interval 60 --duration 270` 并把 cron 改为 `*/15 * * * *`。

### 第 2 步：配置手机推送密钥（Secrets）

打开你的 GitHub 仓库 → **Settings** → **Secrets and variables** → **Actions** → 点击 **New repository secret**，按你喜欢的推送方式**至少添加 1 组**即可：

| 推送方式 | 必填 Secret | 可选 Secret | 获取方法 |
| --- | --- | --- | --- |
| **Bark（iOS 推荐）** | `BARK_URL` | `BARK_SOUND`（默认 `alarm`）、`BARK_LEVEL`（默认 `timeSensitive`）、`BARK_CALL`（填 `1` 可连续响铃 30 秒防漏接） | App Store 安装 **Bark** → 复制推送地址，形如 `https://api.day.app/你的Key` |
| **飞书机器人** | `FEISHU_WEBHOOK` | `FEISHU_SECRET`（如开启了签名校验） | 飞书群 → 设置 → 群机器人 → 添加自定义机器人 → 复制 Webhook 地址 |
| **企业微信机器人** | `WECOM_WEBHOOK` | — | 企业微信群 → 添加群机器人 → 复制 Webhook 地址 |
| **钉钉机器人** | `DINGTALK_WEBHOOK` | `DINGTALK_SECRET` | 钉钉群 → 机器人管理 → 自定义机器人（加签）→ 复制 Webhook 与加签密钥 |
| **Server酱（微信）** | `SERVERCHAN_KEY` | — | 前往 [Server酱](https://sct.ftqq.com/) 绑定微信并复制 SendKey（支持 `SCT...` 和 `sctp...`） |
| **PushPlus（微信）** | `PUSHPLUS_TOKEN` | — | 前往 [PushPlus](https://www.pushplus.plus/) 获取 Token |
| **Ntfy（安卓/iOS）** | `NTFY_TOPIC_URL` | `NTFY_TOKEN` | 手机安装 **ntfy** App，订阅一个难以猜测的随机主题，填 `https://ntfy.sh/你的随机主题` |
| **SMTP 邮件（可选）** | `SMTP_HOST`, `SMTP_USER`, `SMTP_PASS`, `EMAIL_TO` | `SMTP_PORT`（默认 `465`）, `SMTP_FROM` | 如 QQ 邮箱：`SMTP_HOST=smtp.qq.com`，`SMTP_PASS` 填邮箱授权码 |

### 第 3 步：确认 Actions 权限并发送测试推送

1. 进入仓库 **Settings** → **Actions** → **General** → 底部 **Workflow permissions**，确认选中 **Read and write permissions**（用于开票后自动更新 `data/state.json` 去重）。
2. 进入仓库顶部 **Actions** 标签页 → 左侧点击 **Movie Showtime Monitor** → 点击右上角 **Run workflow**：
   - `mode` 选择 **`test`** → 点击绿色 **Run workflow** 按钮。
   - 约 15 秒后，你的手机就会收到测试弹窗通知，且会显示猫眼实时接口连通状态！
3. （可选）如果想提前看看**真实开票通知**长什么样，可以再次点击 **Run workflow**：
   - `mode` 选 **`dry-run`**，`cinema_id` 填 **`234`**（上海和平影都，已开预售），即可在日志里预览真实的场次提醒效果！

---

## ⚙️ 修改监控目标（换影院 / 换电影 / 只盯 IMAX）

编辑根目录下的 [`config.json`](config.json)：

```json
{
  "targets": [
    {
      "id": "shanghai-moviemovie-avengers5",
      "enabled": true,
      "title_prefix": "上海 MOViE MOViE 影城《复仇者联盟5》排片监控",
      "city_id": 10,
      "cinema_id": 37534,
      "cinema_name": "MOViE MOViE 影城（前滩太古里店）",
      "movie_id": 1474442,
      "movie_name": "复仇者联盟5",
      "keywords": ["复仇者联盟5", "复联5", "Avengers: Doomsday", "Doomsday"],
      "hall_keywords": [],
      "date_filter": [],
      "time_start": "",
      "time_end": "",
      "only_notify_preferred": false,
      "preferred_slots": [
        { "date": "2026-12-16", "time_start": "19:00", "time_end": "", "label": "12.16 晚19点后" },
        { "date": "2026-12-17", "time_start": "19:00", "time_end": "", "label": "12.17 晚19点后" },
        { "date": "2026-12-18", "time_start": "19:00", "time_end": "", "label": "12.18 晚19点后" },
        { "date": "2026-12-19", "time_start": "13:00", "time_end": "20:00", "label": "12.19 13:00~20:00" }
      ],
      "purchase_url": "https://m.maoyan.com/shows/37534?movieId=1474442"
    }
  ]
}
```

- **默认策略（`only_notify_preferred: false`）**：只要影院有票就会通知你；一旦包含上面 4 个重点时段，标题会标出 `🎯【命中重点时段！】` 并把重点场次（含 IMAX 🔥）置顶单独列出，其余场次放在下方汇总。
- **如果想“只推重点时段、完全忽略其他时段”**：将 `"only_notify_preferred"` 改为 `true` 即可。
- **只监控 IMAX 场次**：将 `"hall_keywords": []` 改为 `"hall_keywords": ["IMAX"]`。
- **同时监控多家影院 / 多部电影**：在 `targets` 数组里多复制一段对象，保证每个 `id` 唯一即可。

### 如何查询其他影院的 `cinema_id` 和影片 `movie_id`？

本地直接运行内置查询命令（上海 `city=10`，北京 `city=1`，广州 `city=20`，深圳 `city=30`）：

```bash
python3 main.py search --city 10 --cinema "MOViE MOViE"
python3 main.py search --city 10 --movie "复仇者联盟5"
```

---

## 💻 本地测试命令

```bash
# 1. 仅拉取线上排片并预览（不推送、不改状态）
python3 main.py run --dry-run

# 2. 本机每分钟持续监听（按 Ctrl+C 停止）
BARK_URL="https://api.day.app/你的Key" python3 main.py run --interval 60

# 3. 用上海已开预售影院（如江桥万达 12）模拟预览开票与重点时段提醒
python3 main.py run --dry-run --cinema-id 12

# 4. 本地测试推送（以 Bark 为例）
BARK_URL="https://api.day.app/你的Key" python3 main.py test

# 5. 运行单元测试
python3 -m unittest discover -s tests -v
```

---

## ⚠️ 温馨提示

1. **GitHub Actions 定时精度**：GitHub 官方免费定时任务在高峰期通常会有 1–5 分钟左右的调度延迟，但对于监测影院开预售完全够用。
2. **关于猫眼云端访问**：如果偶发海外云端节点被猫眼风控，脚本不会尝试绕过人机验证，而是安全记录错误并在连续失败 6 次后向你发送异常告警；如遇到该情况，只需将同一份代码放到本机 Mac 用 `cron` / `launchd` 定时运行 `python3 main.py run` 即可无缝接管。
