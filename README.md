# 物流异常单查询（Order Tracker）

Windows 本地桌面程序：读取导出的订单 Excel → 筛选「已发货」订单 → 用 Playwright 有头浏览器批量到承运商官网查询物流轨迹 → 找出**只有面单已创建、没有后续物流更新**的异常单并导出。需要时可接入 Haloo POD 订单查询助手（Chrome / Edge 扩展），自动补全 POD 订单信息并导出合并表格。

仓库：<https://github.com/yunyanyuweiji/order-tracker> ｜ 安装包下载：<https://github.com/yunyanyuweiji/order-tracker/releases>

![浅色界面](docs/ui-light.png)

<details>
<summary>深色界面</summary>

![深色界面](docs/ui-dark.png)

</details>

## 功能

- Excel 拖拽 / 选择导入；支持「跟踪号 / 追踪号 / 运单号 / 物流单号」等列名别名。
- 仅保留「订单状态」包含 **已发货** 的订单一同查询。
- 支持承运商：**GOFO、USPS、SwiftX、UPS**（美国站常用）。不支持官方 API，全部为网页自动化。
- 有头（可见）浏览器 + 拟人化等待；遇到 Cloudflare / 验证码 / 风控时暂停并弹出醒目的「等待人工验证」提示，人工处理后可继续；仍失败则记录跳过。
- 按承运商分组批量查询（GOFO 100 / USPS 35 / SwiftX 20 / UPS 25 一批），支持 USPS 独立通道并发、查询冷却（防 IP 限流）。
- 浏览器跟随 **Windows 系统代理**（Clash 等请打开「系统代理」，默认端口如 `127.0.0.1:7897`）。
- 结果导出 Excel：保留原订单所有列，并追加 9 列查询结果。
- **POD 联动**（新增 3 个按钮）：
  1. `连接 POD`：启动本地桥（`127.0.0.1:47821–47830`）并检测 Haloo POD 插件版本；不满足要求时弹窗提示联系管理员获取最新插件。
  2. `POD 自动查询`：仅在本地桥连接且插件版本通过后出现；把已查出的异常单号交给浏览器插件，在 Haloo POD 中查询订单信息，超过 100 个自动分批。
  3. `导出合并表格`：在 POD 结果返回后出现；把 POD 订单信息与物流异常查询结果按物流单号合并到**一张工作表**（前 9 列保持公司模板列位）。
- **Premium Soft UI**：蓝白极简、柔和圆角、低饱和状态色；支持浅色 / 深色主题切换，主题偏好独立保存（`%LOCALAPPDATA%\OrderTracker\ui_theme.json`），不污染业务配置。
- **自动更新**：启动后后台检查 GitHub Releases 最新版本；右下角低调显示版本号，有新版本时出现更新徽标。下载安装包并校验 SHA256 后，由用户确认再运行安装向导；失败或校验不通过会弹窗提示。

## 安装与运行

- 系统：Windows 10 / 11（64 位）。
- 浏览器：已安装 Google Chrome 或 Microsoft Edge（Playwright 使用系统浏览器，不额外打包内核）。
- 从 Releases 下载对应版本的安装包，例如：
  - `OrderTracker_Setup_v1.22.0.exe`（最新版；Release 资产用 ASCII 文件名，安装后程序仍为「物流异常单查询」）
  - 历史版本 `OrderTracker_Setup_v1.19.0.exe`、`OrderTracker_Setup_v1.20.0.exe`、`OrderTracker_Setup_v1.21.1.exe` 同样发布在 Releases 中。
- 若从源码运行：Python 3.12，`pip install -r requirements.txt`，执行 `python main.py` 或 `run.bat`。

### 使用步骤

1. 导入 Excel（第一张工作表、第 1 行表头；表头需包含「订单状态」「跟踪号」或别名），程序筛选「已发货」。
2. 设置等待时间、并发承运商数、USPS 并发数、严格模式等（等待前后默认 5–10 秒）。
3. 点击「开始查询」，实时日志显示进度；遇到验证码/拦截会在顶部出现黄色提示条，到弹出的浏览器中处理完点「已处理，继续」，浏览器窗口会自动回到前台。
4. 查询完毕后点「导出异常结果」，得到含原订单列 + `承运商 / 查询结论 / 轨迹条数 / 最新轨迹 / 轨迹摘要 / 备注 / 是否异常 / 是否需复核 / 查询用时` 的 Excel。
5. 如需补全 POD 订单信息：
   - 安装扩展 `pod_extension/HalooPOD订单查询助手`（v1.8.0，Chrome / Edge 开发者模式加载，详见 `pod_extension/安装说明.txt`），并登录 `https://hailaopod.com/`；
   - 点 `连接 POD`，等待插件握手成功（若平台扩展处在休眠，可点一下浏览器工具栏扩展图标唤醒）；
   - 点 `POD 自动查询`，等待结果返回；再点 `导出合并表格`。

### 异常判定

- 页面仅有一条轨迹，且状态属于面单创建类（如 `Shipping Label Created`），不含 `In Transit`、`Delivered` 等后续状态 → **异常**（只有面单没有更新）。
- 「严格模式」只把唯一一条轨迹且确认为面单创建的订单判为异常；多条轨迹或语义不确定的结果归为「待复核」。
- 多次重试仍未拿到轨迹（验证码未处理、页面结构改版、超时等）→ 记录「查询失败，跳过」并继续下一个单号。

## POD 联动协议（本地桥）

- 桌面端在 `127.0.0.1` 的 `47821–47830` 端口选择可用端口，提供本地 HTTP JSON API：`/api/ping`、`/api/hello`、`/api/poll`、`/api/progress`、`/api/result`。
- 仅接受 `Origin: chrome-extension://…` 的扩展请求；要求插件协议版本与插件版本 `>= 1.8.0`。
- 插件后台轮询本地桥获取任务，把异常单号分批在 Haloo POD 中查询后回传；未查到或出错的单号也会如实标注。
- 合并导出：单张工作表。前 9 列保持 POD 模板列位：`时间 / 店铺名称 / 小组 / 运营人员 / 创建时间 / 商户订单号 / 物流单号 / 物流类别（公式） / 工厂`，其后追加原订单列与物流查询列；按物流单号左连接，POD 多订单会展开为多行，查不到的保留异常行并标注未查到。

## 数据与隐私

- 公开仓库只包含程序源码、脱敏演示数据与规范文档，不包含个人订单 Excel、真实运单 / 店铺信息、调试脚本与测试文件。
- 运行时的订单 Excel、导出结果、日志、主题与更新缓存都保存在本机，不会上传到第三方服务器（只有自动更新会访问 GitHub Releases 接口）。
- 请仅查询你有权查询的订单；使用本工具时请遵守各承运商与平台的使用条款。

## 自动更新

- 地址：`https://api.github.com/repos/yunyanyuweiji/order-tracker/releases/latest`。
- 程序版本号见 `tracker/updater.py` 的 `APP_VERSION`（当前 `1.22.0`）。
- 发现新版本后，右下角出现「发现新版本 vX」徽标，展开的更新窗展示更新说明；点击「下载安装包」后下载到 `%LOCALAPPDATA%\OrderTracker\updates`，通过 GitHub 提供的 SHA256 摘要（或同 Release 的校验和资产）校验；校验通过后由用户点击「运行安装包」启动安装向导。
- 检查失败 / 下载失败 / 校验失败都会给出提示。

## 从源码构建

```bat
pip install -r requirements.txt pyinstaller
build.bat           :: PyInstaller 打包到 dist\物流异常单查询\，并带 pod_extension
build_setup.bat     :: 需要 Inno Setup 6（ISCC.exe）；输出 dist\安装包\物流异常单查询_Setup_vX.Y.Z.exe
```

- 安装脚本为 `installer.iss`（AppId 固定，升级不产生第二个程序）。
- 插件在 `pod_extension/HalooPOD订单查询助手`，由安装包自动附带。
- 本项目不包含自动化测试脚本；开发者的本地回归脚本位于未公开的 `scripts/` 目录。

## 版本说明

| 版本 | 说明 |
| --- | --- |
| v1.19.0 | 多承运商批量查询、有头人工验证、UPS 单条时间轴、USPS 并发、Inno 安装包、自动更新雏形 |
| v1.20.0 | 慢网批量收工修复、GOFO/UPS 禁逐条单查、CORS 风控黄条、窗口自适应 |
| v1.21.1 | POD 本地桥 + 扩展 v1.8.0 握手、POD 联动三按钮、Premium Soft UI 浅/深主题、图片图标 |
| v1.22.0 | GitHub Releases 更新器（SHA256 校验 + 手动确认安装）、更新失败提示、版本号移到右下角、移除顶部「检查更新」按钮、公开脱敏源码 |

## 设计规范

界面统一遵循 [Premium Soft UI 规范](docs/PREMIUM_SOFT_UI.md)（蓝白配色、浅 / 深双主题、柔和圆角、统一按钮和输入控件、字体排版与可访问性）。

## 许可证 / 免责声明

本项目仅供学习与个人/内部订单物流核对使用。因各承运商与 Haloo POD 站点改版、风控策略变化导致的查询失败属正常情况，请人工复核重要结论；因使用本工具产生的任何纠纷由使用者自行承担。
