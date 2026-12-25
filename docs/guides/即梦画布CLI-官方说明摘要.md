# 即梦画布 CLI 使用说明摘要

更新于 2026-12-25。项目安装 `dreamina-canvas 1.6.1`（`be699c4e`，public / cn）。使用[官方安装器](https://jimeng.jianying.com/canvas-cli/install.sh)和项目原目录。独立短剧画布使用 `jimeng-novel 1.0.24`。选用渠道和实际交付操作见[双平台制作与交付](即梦双平台制作与交付.md)。

本版沿用 `schemaVersion: "2"`。1.5.1 引入 3D 模型节点、视频翻译与可译性检查、资源上传本地预检和字幕附件下载。单镜执行器接受规范小写 UUID 及工作流资源号（如 `resource_123-0`）。保存中断后按原节点号回读类型、完整镜头参数及参考顺序，再决定是否继续保存。[工作流执行规格](../workflow/workflow-execution-spec.md#8-验证状态)

本文件维护当前操作要点。[网页与 CLI 逐项核验](../evidence/即梦网页功能与CLI逐项核验-2026-10-31.md)维护功能覆盖、实测结果与证据边界；[画布与导演台指南摘要](即梦短剧工作室-画布与导演台指南摘要.md)介绍网页制作方式。后续升级后重新核对，不累积已被替代的操作说明。

依据：[官方 CLI 说明](https://bytedance.larkoffice.com/wiki/QO66wGahSiakEHkJbxIcNBtDnAc)的既有阅读记录，以及本轮读取的安装 Skill、实时 `schema`、帮助和模型目录。可执行命令以已安装版本为准。

## 工具与能力发现

- 本机二进制为 `.tools/bin/dreamina-canvas`。独立短剧项目的 `jimeng-novel` 命令见[短剧 CLI 入口](../../README.md#即梦短剧-cli当前入口)。
- 先查询 `--version`、`schema`；导演台子命令查 `schema director`。
- 需要专项创作预设时，用 `skill list --source official --keyword "<关键词>" --format json` 查询官方目录，也可用 `--id` 精确查询。需要本人预设时选 `--source personal`。选中后按 `.tools/skills/dreamina-canvas-cli/SKILL.md` 的步骤读取，官方归档先校验 SHA-256。
- `auth status` 查看本地认证状态；`auth account` 查询服务端账号、会员、积分余额与到期明细。
- 按类型执行 `model ls --type video` 等命令。按名称查找用 `model ls "<模型名>" --type video`，看完整规格用 `model "<模型 ID>"`，创建节点使用目录返回的 `model` 值。
- 用 `voice ls --model "<模型 ID>" --count 50` 查询指定模型的音色。分页和音色结果按模型放在 `data.models` 中，将所选条目的 `voiceId` 传给 `--voice-id`。
- 可用 `catalog list --type video,audio --voice-model "<模型 ID>"` 并行读取模型目录及指定模型的音色首页。
- CLI 画布使用 UUID 项目标识。短剧工作室数字 ID 项目与 CLI 的映射尚未确认，不直接代入。
- 角色设定板、脸身分离图、场景设定板已于11月2日核对网页结构与部分输入校验；该次画布 CLI 核验没有发现专用入口。脸身分离还涉及特写、三视图遮挡与拼图，不能用一次通用图生图冒充。实测边界及《促织》人工交接包见[逐项核验报告第十二节](../evidence/即梦网页功能与CLI逐项核验-2026-10-31.md#十二角色设定板脸身分离图与场景设定板专项核验)。

## 常用操作

| 任务 | 当前命令与参数 |
|---|---|
| 画布 | `canvas create/ls/use/current`；使用返回的实际项目 ID 与 webUrl |
| 上传、查询、下载 | `resource upload/get/download`。工作流显式指定 `--project-id`，下载沿用原资源和画布。`resource download <id> --url-only` 只取临时链接，不与 `--output` 同用 |
| 同步建卡 | `resource upload --as-node` 用于本地图片、视频和 GLB。独立适配器要求稳定资源号，核对 `nodeId` 和 `savedDraftVersion`，避免重复建卡。 |
| 画面工具 | `preset ls --refresh` 读预设。视频可用 `--style`、`--palette-preset` 或 `--palette-id`、可重复的 `--camera-motion`。按当前模式的 `toolKinds` 和 `toolMaxCounts` 选择，色板互斥。 |
| 原片复刻 | `node recreate video inspect` 只读检查。复刻参数用 `node recreate video --dry-run` 配合实际输入校验。正式执行需要专用授权，不能使用普通 `node confirm` 凭证。 |
| 3D 模型 | `model ls --type model3d` 取模型、模式和参数；`node create model3d`、`node edit model3d` 支持模型声明的文生、图生或加纹理。本地上传使用自包含的 GLB，先用 `resource upload --type model3d --file 模型.glb --dry-run` 检查。 |
| 视频翻译 | `node translate video inspect` 查源片资格与目标语言，`node translate video --dry-run` 校验本地参数。获批后逐语种记录提交号，用译版资源的 `resource download --attachment subtitle` 取字幕。 |
| 文本 | `node create/edit text --text`；保存文本不等于运行网页文本 AI |
| 图片 | `node create/edit image`，模式用 `--mode t2i` 或 `--mode i2i`，结合 `--prompt --model --ratio --resolution --count --ref`。`--background` 的可用值按 `model <模型 ID> --type image` 的模式规格选用，编辑时省略会保留旧值 |
| 视频 | `node create/edit video`，模式用 `--mode t2v`、`--mode first_last_frame` 或 `--mode m2v`；单首帧和双帧均可使用 `first_last_frame`，混合参考使用兼容的 `m2v` 模型 |
| 朗读配音 | `node create/edit audio --mode tts --voice-id "<voiceId>"`。指定模型时从其目录选音色，并按目录声明用 `--scenario text-reading` |
| 全能配音 | `--mode tts --model seed_audio_v1 --scenario omni-dubbing`，按目录限制使用音色及参考素材 |
| 音乐 | `--mode music --model <目录返回值> --duration <允许时长>` |
| 通用主体 | `node create/edit element --main --auxiliary --voice`；不等于完整短剧角色档案管理 |
| 基础时间轴 | `node create/edit timeline --clip --audio-clip`；不覆盖网页完整多轨编辑器 |
| 节点查询 | `node ls --project-id "<projectId>" --type video` 查定位摘要，`node show --project-id "<projectId>" --node-id "<nodeId>"` 读完整配置 |
| 报价与运行 | `node quote/confirm/run`；保存节点与提交生成分开 |
| 恢复任务 | `operation status/wait <原 submitId>` |
| 后编辑 | `node upscale image/video`、`node cutout image`、`node interpolate video`、`node depth-capture video`。1.5.2 历史核验列出 1080P、2K、4K、6K、8K，按目标模型查可用档位。 |
| 提示词视频编辑 | `node video-edit --node-id "<源视频节点 ID>" --prompt "<编辑指令>"`。支持 `--ref node:<ID>` 或 `--ref res:<ID>`，后编辑积分凭证与任务按本操作处理。先用 `--dry-run` 核对本地参数 |
| 样片转正 | `node promote video-sample`；转正规格、费用与有效期另行核对 |
| 工作流 | `workflow capabilities/ls/get/quote/confirm/run/wait/cancel`。输入结构和恢复身份以当前 schema 为准。 |
| 工作流模板 | 1.5.2 增加 `workflow template` 命令组，涵盖列表、详情、从分组创建、实例化和进度查询。当时的本人模板列表返回 `20203`。 |

具体比例、时长、分辨率、数量及素材组合，取当前模型目录与调用契约的交集。目录有某项规格，不代表所有模式都可传该参数。例如，当前 `text-reading` 不接受 `--ref`，全能配音才允许对应参考。

## 引用与输入

- 画布中已有来源节点时，优先使用 `--ref node:<node-id>`；需要固定具体素材时用资源引用。跨画布复用时保留回执的 `resourceId` 与 `sourceProjectId`，按写入命令的 schema 用 `--resource-source` 提供来源。
- 引用主体主图、声音及辅助素材，分别使用对应的绑定参数；生成前确保素材已可用。
- 修改生成配置时提供完整有效参数和全部引用，避免遗漏引用或无意改变生成方式；元数据修改按当前契约单独处理。
- 运行前核对回读的来源、顺序及节点连线，不能只看请求成功。
- `--dry-run` 只做本地格式检查；不验证素材资格、服务端模型准入、余额或生成结果。

## 导演台

- `director catalog --kind builtin|character|motion` 发现类型、素材与参数。
- `director create/show/pull/apply/push` 管理场景；带 `--file` 的本地工作副本修改，只有再次 push 才发布回画布。
- 对象、姿势、相机、关键帧、分镜使用目录中实际列出的类型化命令。
- `director preview` 预览；`director export --type image|video` 导出截图或动态参考。当前机器已成功导出并检查 PNG 与 H.264 MP4。
- `--to-canvas` 把导出媒体回传画布，本轮只核对接口，未执行回传。它与保存可编辑导演台是不同操作。
- 动态参考须与角色外观、场景及文本共同使用；导演台视频导出不等于通用素材时间轴成片导出。

## 时间轴边界

- `--clip` 表达画面序列；图片可以设时长，视频可以设截取、速度与音量。
- `--audio-clip` 表达音频序列，支持起点、截取、速度及音量。
- 当前配套协议要求片段来源可用、单次总 clip 不超过 20、音频片段不重叠、截取不超出真实素材长度。
- 未找到字幕轨、字幕样式、任意多音轨混音及通用时间轴成片导出的明确 CLI 入口。
- 需要这些功能时，由用户完成网页操作，或使用已验证的本地后期与剪映流程，再核对结果继续。

## 积分与恢复

- `resource get` 的 `creditsAmount` 是提交时的预扣快照，不随退款更新。按[最终账单](即梦双平台制作与交付.md#恢复和结算)登记实际扣除和退还。没有凭证时继续预留。
- 批次按项目及每个节点的原提交号恢复。配置变更、上游实际选图变化或同价换图时停止送拍。已受理任务仍按原号查询。

- 常规节点 create/edit 不带 `--run` 时只保存；运行前查询实际报价，按已有授权范围和积分上限提交。
- 后编辑命令通常直接提交，不依赖 `--run`；只有明确声明无副作用的 `--dry-run` 才是本地检查。
- 报价不等于扣费批准；服务端报价超过授权范围时不提交。
- 超时后在原 CLI 状态目录按原 `submitId` 或 `operationRef` 续查。空状态目录可能无法确认原任务，下载失败时重试同一资源。
- 样片、转正、超清是不同费用项；样片低价不等于最终镜头成本。
- 任务受理、终态、素材可用与实际文件验证分别记录。

## 验证范围

2026-12-25 用 1.6.1 对照仓库留存的 1.5.2 规格。命令树新增表格节点、复刻、预设和更新入口。读取既有节点、操作、资源和视频目录，运镜预设的本地预演与适配器输出相符。已检查下载链接和直接建卡的声明字段，未据此认定已验证线上写入、扣费或退款。见[本机检查](../dev/environment-check.md)。

2026-12-10 对比 1.5.1 与 1.5.2 的命令规格和既有视频节点的只读回执。两版均能读取同一节点，样本的报价均不可确认。1.5.2 上传预检接受 GLB、拒绝 OBJ，当前环境的模板列表返回服务端暂未开放。

2026-12-04 对比 1.5.0 与 1.5.1 的命令规格；读取 3D 模型目录，用本地 dry-run 验证文生 3D、OBJ 上传与视频翻译。已有视频通过只读翻译检查（`preflight.status=ready`，15 个可选语种，本次源片时长上限 6 分钟）。此次未提交云端生成或译制。

2026-11-27 在 1.5.0 实查官方预设目录。通用 schema 与 1.4.2 对比仅新增 `skill` 命令组及其 `list` 子命令。深度动捕核对了配套指南及 `node depth-capture video --help`，实际转换和迁移随制作验证。

2026-11-25 在 1.4.2 验证登录、画布列表、既有视频节点读回及 `node video-edit --dry-run`。同一批既有样本在 1.4.1 和 1.4.2 均返回不可确认报价，回执结构和错误码一致。当前账号 14 个图片模型的详情查询均成功，未返回背景枚举。本轮的新增能力验证限于命令契约、目录和本地参数检查。

2026-11-23 已在 1.4.1 验证账号、模型与音色目录、`node ls` 和既有视频的报价及恢复下载。配音新参数通过 `--dry-run`。本轮实机验证使用既有云端数据。

2026-10-31 至 11-02 的参数检查、三种媒体下载、导演台本地编辑及截图／MP4 导出，详见 [1.2.0 逐项核验报告](../evidence/即梦网页功能与CLI逐项核验-2026-10-31.md)。

2026-11-02补充真实文生图验证：实时目录返回9个图片模型；用 `seedream_5.0_pro` 的 `t2i` 完成1张2K、4:3图片。节点保存、报价8积分、提交、原任务状态查询、资源读取和下载均成功，成图2304×1728，已目视检查。下载字节与SHA256一致；资源元信息标为jpeg，实际文件为PNG，按实际格式保存。该结果仅验证这一次请求，不代表其他模型或模式均已验证。详见[试作记录](../../assets/liaozhai/cuzhi/dengxia-huchong-jimeng-v1.prompt.md)。
