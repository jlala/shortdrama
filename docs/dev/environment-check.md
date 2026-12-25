# 本机环境检查

## 2026-12-25 双平台工作流

| 入口 | 当前版本 | 本轮核验 |
|---|---|---|
| `.tools/bin/dreamina-canvas` | 1.6.1 · `be699c4e` | 读取历史节点、操作、资源、视频模型与预设，运镜参数通过本地 `--dry-run` |
| `jimeng-novel` | 1.0.24 · `91c487a4` | 读取历史节点、模型规格和原任务。`query-result --no-canvas` 的项目、节点、线程和运行号与本地记录相符 |
| 本地剪辑 | FFmpeg、ffprobe、libass | 实片隔离复现的 2,037 帧、音频包和末帧均匹配，锁版回读通过。另测短镜拆分、非整秒音频包和附件改动 |

### 升级后复测

先读项目内画布 Skill 与已安装的 `jimeng-drama`。从仓库根目录运行以下命令，不需要指定作品目录。

```sh
.tools/bin/dreamina-canvas version
jimeng-novel version
PYTHONDONTWRITEBYTECODE=1 SHORTDRAMA_CHECK_CLI=1 python3 -m unittest tests.test_cli_contracts -v
PYTHONDONTWRITEBYTECODE=1 SHORTDRAMA_CHECK_CLI=1 python3 -m unittest discover -s tests -t . -v
```

`tests/test_cli_contracts.py` 检查六角色的工单加载路径、关键交付项、链接和操作指南示例。设置 `SHORTDRAMA_CHECK_CLI=1` 后，另读全能画布 12 个命令、短剧画布 8 个命令的本机 schema，核对必需参数及全能画布关键返回字段。省略此变量时跳过两项本机检查，仍运行文档和模拟测试。规格删除或改名时，先核对实际命令、适配器和测试，再更新操作说明。

模拟回执覆盖授权、预算、退款、同价换图、混合状态和防重复提交。线上只读与本地预演均不能代替真实付费生成或退款验证。可选动态样本测试需要 `SHORTDRAMA_MOTION_CASES`，三维导出测试需要可导入的 `bpy`。旧安装包和旧二进制已清理，下方路径仅用于追溯当时记录。

## 2026-12-04 即梦 CLI 与自动化

| 工具 | 版本与实测 |
|---|---|
| 全能画布 | `dreamina-canvas 1.5.1`（`c252fd2a`，macOS arm64）。已核对登录、命令规格及 3D 模型目录，文生 3D、模型上传、视频翻译通过本地 dry-run。已有视频的翻译检查返回 ready，列出 15 个目标语种。 |
| 短剧创作 | `jimeng-novel 1.0.14`（`fe8087f6`）。已核对登录、配套 Skill、批量建卡的输入规格和官方音色目录。用已有任务的原画布、线程、运行号和空间实查了单镜积分明细。 |

本次批量写入、提交中断与恢复通过模拟回执测试。真实服务的核验采用只读查询；当时的升级目录为 `.tools/upgrades/jimeng-2026-12-04.q4C65b/`。

## 2026-11-27 即梦 CLI 更新

| 工具 | 当前安装与验证 |
|---|---|
| 即梦画布 | `.tools/bin/dreamina-canvas` **1.5.0**（`c801c438`，macOS arm64，public / cn）。项目内 `.tools/skills/dreamina-canvas-cli/` 的 26 个文件与已校验的官方归档一致。登录、通用及导演台 schema、视频模型目录和 `skill list` 官方预设查询通过。 |
| 即梦短剧 | `~/.local/bin/jimeng-novel` **1.0.12**（`1ff58bbe`）。Codex、Agents、Claude 的 `jimeng-drama` 都指向同一发行版本。登录、已有画布和图片模型目录读取通过；`canvas shots` 核对到本地帮助，`node tool list` 与已有视频节点的编辑及抽帧报价通过。 |

本轮对新增能力的核验限于帮助、目录和只读报价。画布归组、节点派生和深度动作迁移留待实际制作时按对应步骤验收。

当时使用的升级目录为 `.tools/upgrades/jimeng-2026-11-27.kdAPHa/`。旧版本的执行验证保存在下方对应记录。

## 2026-11-25 即梦 CLI 升级与复核

| 工具 | 当前安装与验证 |
|---|---|
| 即梦画布 | `.tools/bin/dreamina-canvas` **1.4.2**（`343d951f`，macOS arm64，public / cn）。校验发行包 SHA-256，更新项目内 Skill。登录、画布列表、既有视频节点读回和视频编辑 `--dry-run` 通过。[当前 CLI 说明](../guides/即梦画布CLI-官方说明摘要.md) |
| 即梦短剧 | `~/.local/bin/jimeng-novel` **1.0.11**，同步更新 `jimeng-drama` Skill。登录、短剧画布既有首尾帧节点读回和报价通过。已核对 HTTPS 引用及同步音频契约。[短剧 CLI 入口](../../README.md#即梦短剧-cli当前入口) |

## 本机迁移后的历史检查（2026-10-22）

检查日期：2026-10-22，用户时区Asia/Shanghai。目录：`/Users/jiela/jlala/shortdrama`。macOS 15.7.4（arm64）。项目从另一台电脑迁移而来，上下文恢复见[跨电脑对话恢复记录](../香虫虫-跨电脑对话恢复记录.md)。

| 项目 | 观察结果 | 开发影响 |
|---|---|---|
| Git | 当前目录不是Git仓库 | 文件改动没有版本记录 |
| Python | PATH中的`python3`为`/Library/Frameworks/Python.framework/Versions/3.12/bin/python3`，3.12.9；系统`/usr/bin/python3`为3.9.6 | 两者均满足3.9+，程序只用标准库 |
| Node | `/Users/jiela/.nvm/versions/node/v23.6.0/bin/node`，23.6.0；全局及项目内均未找到`sharp` | `runs/xiangchongchong-local-v01/src/render.cjs`依赖sharp，在本机复现需要先安装 |
| FFmpeg / ffprobe | Homebrew `ffmpeg 9.0.2_1`，位于`/opt/homebrew/bin`，在PATH中优先于`/usr/local/bin` | 媒体探测、完整解码、H.264（libx264）/AAC合成可用 |
| 字幕烧录 | 该版本不含libass（没有`subtitles`滤镜）；中文字体可用：Arial Unicode MS | `render --burn-subtitles`不可用；SRT侧车字幕不受影响。用户已选择暂不烧录、保持当前FFmpeg；需要时改装`ffmpeg-full` |
| 旧FFmpeg | `/usr/local/bin/ffmpeg`为evermeet.cx 7.1独立版，没有配套ffprobe | PATH顺序在后，不会被程序使用；未删除 |
| 中文旁白 | macOS `say`有Tingting、Eddy等zh_CN音色 | 临时旁白与香虫虫试样所用音色可用 |
| dreamina-canvas | 迁移后`.tools/bin/dreamina-canvas`为arm64可执行文件，执行`--version`时被系统强制结束（退出码137）；随后`.tools/bin/`为空，文件已不存在。系统日志中未找到删除原因 | 即梦CLI当前不可用，`workflow.py`的平台命令无法运行；用户已选择暂不重装，先在网页生成后用`production.py import`导入；恢复CLI时需重新用官方安装器安装并重新登录。`.tools/schema.json`、`video-models.json`及Skill文档仍在 |
| 可灵 CLI | `.tools/kling/node_modules/.bin/kling`，`@klingai/cli-cn` 0.2.3，2026-10-24 装在项目内，未全局安装；已用浏览器 OAuth 登录，凭证在 `~/.kling/.credentials` | 可查询模型与账户；账号为非会员、命令行可用灵感值为0，暂不能提交生成。详见 `.tools/kling/README.md` |
| 项目规则 | 项目目录及`/Users/jiela`、`/Users/jiela/jlala`下没有AGENTS.md或CLAUDE.md | 无额外规则 |

当时运行工作流和本地制作测试（当前复跑命令为 `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest test.test_workflow test.test_production`），共25项，24项通过，1项因缺少libass跳过（`test_visible_subtitles_and_narration_gain_in_actual_output`）。

实测：`production.py inspect`已完整解码`runs/xiangchongchong-image-v02/inputs/视频节点 1.mp4`（5.04秒，720×1280，24fps，H.264＋AAC）。该片段由用户在LibTV生成，画面带平台水印。

“未找到”指本次PATH或指定路径中的结果，不代表整块磁盘都没有。本次没有读取即梦账号的登录状态、积分或会员权益。

## 原电脑历史记录

以下为原电脑`/Users/jlala/ai/shortdrama`的检查，保留作历史参考；其中路径和版本不代表当前电脑。

### 2026-10-13 首次检查

首次检查为只读发现；本轮随后安装官方CLI并完成用户授权登录，没有提交生成。

| 项目 | 观察结果 | 开发影响 |
|---|---|---|
| 项目文件 | 初始仅有ai-short-drama-workflow.md | 没有可继续维护的现成程序 |
| Git | 当前目录不是Git仓库 | 后续是否初始化另按实现安排；当前文档保存在工作目录 |
| Python | `/usr/bin/python3`，3.9.6 | 可先用标准库实现本地数据/状态/计划 |
| Node | `/Users/jlala/.nvm/versions/node/v22.22.3/bin/node`，22.22.3 | 可用；第一版不要求同时使用两种运行时 |
| dreamina-canvas | 项目.tools/bin/dreamina-canvas，版本1.0.2；不在全局PATH | 实际schema和本地参数验证完成，成功生成未验证 |
| 即梦Skill | 项目.tools/skills/dreamina-canvas-cli/SKILL.md；已读技术协议 | 按当前安装版使用，不套旧路径 |
| FFmpeg | command -v未找到 | 暂不能验证粗剪合成 |
| ffprobe | command -v未找到 | 暂不能进行实际媒体探测 |
| 项目/父目录规则 | 已读取`/Users/jlala/AGENTS.md`；项目及其余父级候选未发现AGENTS.md | 所列FEDO能力与本项目无直接关联，不调用 |

“未找到”指本次PATH/指定文件路径中的结果，不声称整个磁盘没有安装文件。本轮已完成用户在Chrome确认的CLI授权；获准进程中auth status为loggedIn=true，实际视频模型目录可读。canvas ls/创建返回service.10000、reason=vip_membership_required，无法验证画布成功路径。未读取积分余额、音色或剪映可控能力，不导出凭据。

后续接入记录至少保存：入口位置、version、发现日期、当前Skill/schema、验证过的命令与脱敏返回、账号权益状态和未验证项。安装成功后再填写，不能从设计文档模板推断可用。

评审后的开发顺序以[6项任务](development-tasks.md)为准：优先验证正确CLI，缺工具时仅先做镜头输入与状态文件；不为等待平台接入开发通用计划器或模拟平台。真实单镜头验证需要已选图片、账号能力和明确生成预算；粗剪合成在整集制作时按需接入媒体工具。

本轮安装来源：即梦官方canvas-cli/install.sh；二进制与Skill使用安装器公布的发行目录。通过安装器支持的DREAMINA_CANVAS_INSTALL_DIR与DREAMINA_CANVAS_SKILL_DIR安装到项目.tools，没有修改全局PATH。CLI业务恢复记录使用项目内.cli-state，认证仍使用系统存储。

普通沙盒进程auth status可能看不到系统登录；同用户的获准进程中登录已确认。后续可在普通终端运行；Agent环境需要时只为实际命令申请权限，不清理或迁移凭据。

用户已选择：暂时没有会员，先完成本地开发。实机保存/报价/生成待恢复账号能力后进行，没有产生画布链接、真实素材或付费任务。

### 2026-10-15 本地制作能力补充

- 已通过Homebrew安装FFmpeg 9.0.1_1及ffprobe，程序可从PATH或/opt/homebrew/bin发现；本地媒体探测、完整解码和H.264/AAC合成均已实测。
- macOS say已安装Tingting中文音色，咖啡临时旁白约3.24秒，已保存为48kHz双声道WAV。
- 咖啡静态预演720×1280、24fps，视频轨6秒、容器约6.02秒；具有AAC音轨。未生成AI动态或请求即梦会员能力。
- 当前共24项自动测试通过；真实媒体集成测试不依赖即梦或ComfyUI服务。
- 上面的2026-10-13记录为历史检查；当前使用步骤和范围以README与执行规格v0.3为准。

### 2026-11-06 即梦画布CLI升级

- `.tools/bin/dreamina-canvas` 已由1.2.0升级到1.3.0（commit `c6a5530a`，public / cn，macOS arm64），配套Skill更新到 `.tools/skills/dreamina-canvas-cli/`，不再使用旧的同名嵌套目录。
- 使用官方安装器与公布的SHA256清单校验发行包；当时的 1.2.0 备份目录为 `.tools/upgrades/dreamina-canvas-1.3.0/backup-1.2.0/`。版本、schema差异与脱敏读取检查保存在该升级目录。
- 本地登录及服务端账户查询正常，既有节点和产物可读；未重新登录、未更改全局PATH、未清理认证或任务恢复记录，未提交生成。
- 响应schemaVersion变为2，新增工作流与模板命令；未执行新增工作流，旧脚本不能仅凭此次只读检查就视为全流程兼容。当前操作入口见[CLI说明](../guides/即梦画布CLI-官方说明摘要.md)。
