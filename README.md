# AI 短剧与漫剧自动化生产工作流

现在可以不依赖即梦会员完成：分镜与提示词导出 → 图片/视频/音轨导入 → 临时旁白 → 静态预演或多镜头粗剪 → 字幕与内部审阅包。剧本和分镜由创作者/Agent设计，程序负责检查、执行和记录。

> **命令运行方式**：本仓库采用标准 `src/` 布局（`src/shortdrama/`），无第三方运行时依赖。在仓库根目录运行命令前附带 `PYTHONPATH=src`（或先 `export PYTHONPATH=src`），统一通过 `python3 -m shortdrama <pipeline|production|workflow> ...` 调用；在具备构建工具的环境中执行 `pip install -e .` 后也可直接使用 `shortdrama` / `shortdrama-pipeline` / `shortdrama-production` / `shortdrama-workflow`。

[双平台制作与交付指南](docs/guides/即梦双平台制作与交付.md)涵盖模型选择、素材绑定、任务恢复、账单导入、连剪拆镜与带字整集锁版。两套 CLI 的参数和回执检查见[环境检查](docs/dev/environment-check.md)。

## 项目级生产入口

### 查看制作进度和历史版本

从仓库根目录执行。省略 `--episode` 查看整部作品，加上集号可查看单集版本和候选来源。

```bash
export PYTHONPATH=src
python3 -m shortdrama pipeline --project-dir projects/demo-work summary --markdown
python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 summary
```

`summary` 从镜头表和台账即时生成，只读、不连接平台。JSON 列出新旧镜头、在剪状态、候选来源、审片、轨道回执编号和各版成片。历史审片通过仅说明该版本曾通过，当前进度以在剪镜头重新核对的结果为准。没有镜头表的归档集单独列出锁版。常规 `--brief-output` 有排拍结果时也附进度统计。

新开集可在项目配置中设置 `"production_policy": {"version": "3", "visual": "2d"}`，启用逐镜出场名单和单人转多人检查。制作三维视频时选择 `3d`。分集继承开工时的规范，原有 v1、v2 工单和锁版不自动升级。详见[出场名单与接续](docs/workflow/workflow-execution-spec.md#入画与换机位)。

### 创建可迁移副本

```bash
export PYTHONPATH=src
python3 -m shortdrama pipeline --project-dir projects/demo-work migrate --to projects/demo-copy --dry-run
python3 -m shortdrama pipeline --project-dir projects/demo-work migrate --to projects/demo-copy
python3 -m shortdrama pipeline --project-dir projects/demo-copy doctor
```

目标必须是新目录。先查看预检的容量、排除项和外部引用。迁移保留源目录，副本关闭付费生成，`.shortdrama-paths.json` 须随副本保留。逐集执行 `verify-final` 核对有镜头表的正式成片，确认交接后只在选定的一个工作目录续作。详细边界见[规范版本与迁移](docs/workflow/workflow-execution-spec.md#规范版本与迁移)。

### 一句话开工

在已有 `project.json` 的作品目录上使用 `produce`。它把原话保存为简报，确定集号和工单类型，再由总导演按工单持续运行。先查看工单可加 `--open-only`。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 produce --brief-output '承接第五集，做第六集，沿用已有分集稿。'
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 produce '只把第六集的台词“等一等”改成“请留步”'
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 produce '继续第六集'
```

“下一集”取最近已锁定集的下一编号，角色单会收到上集交接和已有剧本候选的位置。明确集号和常见请求在本机解析；其他措辞交总导演判断。相同请求在同一集复用原单，已有整集工作可说“继续”。对白局修沿用原有的剪辑、审片两步，优先用绑定底片的校订字幕定位原句，缺少校订字幕时从实片原声定位。重句或范围含混返回 `needs_input` 与可用时码；可在请求中指定“第48至72帧”或“2.0到3.0秒”，起止区间右端不含。已有替换混音可加 `--replacement-audio`，使用其他底片可加 `--base-file`。

`produce` 与 `advance --watch --run-roles` 都会在整集退修后自动跟进责任角色，再把候选送回审片。通过后停在创作者确认。默认每次最多自动跟进三轮整集退修，可用 `--max-reworks N` 调整；相同候选再次收到相同问题时提前交回原工单。原任务受理不确定、素材缺项与超出已有授权时，返回相应核对项。

自动推进返回缺项、待授权、待锁版或返修需核对时，`overview.production_stops` 按集和局修工单列出原因。多次查看同一停点沿用同一编号。实际人工用时可选填，例如 `work-log --stop 1 --minutes 8 --note "回听原声并补入核准混音"`；未登记的工时保留为空。

### 单镜自动视觉检查

每次通过制作工具下载视频、导入实片或交付单镜局修，程序在本地检查运镜、抖动、突变和场景边缘，报告随审片工单交接。有定稿空景时自动拼出对照板。选用时另查实际剪点，下一镜预演再对照自己的定稿空景。配置、重检命令和证据要求见[自动视觉检查与空景接续](docs/workflow/workflow-execution-spec.md#自动视觉检查与空景接续)。

### 六个角色如何接一集

**一个总导演 Agent 持有项目上下文，按工作范围加载角色 Skill。** 开新集时，工单走编剧、导演、美术、摄影分镜、剪辑、审片的完整流程，拍摄期间也会调用审片员放行单镜。已有成片只修一句对白时，总导演另开局部工单，只加载剪辑和审片。每张角色工单都列出本次范围 `route` 及参与角色 `selected_skills`。

| 角色 Skill | 接收 | 交付和验收 |
|---|---|---|
| [编剧](.agents/skills/screenwriter/SKILL.md) | 简报、原作或设定、时长、指定的前集定稿 | 带场次和分镜节拍的剧本。检查人物动机、因果、对白归属和排演总帧数 |
| [导演](.agents/skills/director/SKILL.md) | 分集剧本、时间预算、前情 | 导演台本和[视听脚本](docs/workflow/workflow-execution-spec.md#视听脚本)。逐段并排核对画面、对白、声音、时码和场间承接 |
| [美术指导](.agents/skills/art-director/SKILL.md) | 剧本、视听脚本、已有定稿资产 | 角色、空景、道具和画风的版本清单及实际参考图。程序解码图片，角色核对造型、机位与空间 |
| [摄影分镜](.agents/skills/cinematographer/SKILL.md) | 剧本、视听脚本、已验美术版本 | 可执行镜头表。逐镜检查景别、动作、提示词、计划时长、资产键、验收点及生成依赖 |
| [剪辑师](.agents/skills/film-editor/SKILL.md) | 已审镜头和源帧段、合成审片包 | 候选 MP4、SRT、时间线和剪辑说明。核对来源、源帧范围、声音及实际导出 |
| [审片员](.agents/skills/quality-reviewer/SKILL.md) | 单镜实片及相邻剪点，或剪辑师的整集候选 | 单镜按帧段通过或退回；整集按剧情、画面、声音、连续性和交付五项记录证据。需返修时写明位置、问题、修法及负责角色 |

导演提交一份含 `av_beats` 的台本 JSON，程序按剧本原句生成可读的 Markdown 视听脚本。导演回执的 `details.av_script.file` 和下游工单的 `av_script.file` 指向同一份文件。既有剧集可用 [av-script 命令](docs/workflow/workflow-execution-spec.md#视听脚本)单独补稿。

在新的作品目录初始化 `project.json`（可参考 `examples/project-input.json`）并准备好简报 `brief.md` 后，即可查看第一张工单：

```bash
mkdir -p projects/demo-work
cp examples/project-input.json projects/demo-work/project.json
# 准备 projects/demo-work/brief.md 与可选的既有剧本 projects/demo-work/story/E01.md
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 role-start --brief brief.md
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 role-task
```

`role-task` 给出实际 Skill 全文、上游文件、验收要求和本次 `task_id`。已有剧本也可作为首份交付。以下命令中的 `TASK_ID` 用当前工单返回值替换，每次交接后用 `advance` 取得下一步。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 role-submit screenwriter \
  --task-id TASK_ID --file story/E01.md --note "各场均有可见动作，已核对排演预算"
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 advance
```

在当前对话中，总导演可以直接读取 `role-task` 并提交结果。终端的 `role-run` 每张工单使用独立的 Codex 上下文，载入当前 Skill、简报、定稿版本和返修意见。较大的上集交接、资产映射与候选清单按字段保存为可核对 SHA-256 的完整 JSON。项目锁保护制作记录，单独的总导演锁串行化模型回合。`advance --run-roles` 依工单逐步执行；已下载候选按镜头版本审片，整集退修自动回到责任角色。模型使用计入本机 Codex 账户。可配合 `--watch` 等待已授权的平台任务。模型以只读文件沙箱返回交付物或具体缺项，主进程核对版本后执行和登记。

桌面启动制作可用 `produce --brief-output '制作下一集，沿用已有分集稿。'`。已有工单用 `--episode E01 advance --watch --run-roles --brief-output` 接续。等待与平台轮询在本地进程中运行。`plan --brief-output` 和 `role-task --brief-output` 可单独查看进度；结果含当前镜号、阻塞原因（如有）及完整 JSON 的文件路径和哈希。查看新集时可在简短的新对话用集号接续；创作者的选版与修改意见应随对应工单落盘。

用 `PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 usage` 查看升级后终端角色调用的输入、缓存输入和输出量。结果列出有计数的回合数；桌面对话和图像服务未单列的用量需另行核对。

角色报告缺项时，`role-task` 和 `advance` 会在同一张工单上显示已保存的原因、角色和报告时间。自动推进遇到这张工单会停在 `role_blocked`。补齐材料后可用 `role-run` 重试，也可以直接提交已完成的交付物；输入换版会产生新的工单号。

连续编号的新集开工时自动接收紧邻上一集的定稿交接单，也可用 `--from-episode E0005` 明确指定来源。上游剧本、图片、镜头表或候选发生变化时，工单会回到受影响的角色。整集退回会把证据交给指定角色；通过后，创作者用 `pin-final` 确认审过的同一份视频。各角色的版本快照在作品的 `role-work/`，交付记录在 `state.json`。[角色交接执行规格](docs/workflow/workflow-execution-spec.md#角色交接)

### 缺图自动制作与签收

美术或摄影发现缺图时，可以在自己的工单先提交 `image_requests`。每张图单独写 `asset`（资产版本或镜头与视图）、`kind`、`prompt` 和项目内参考图路径 `references`。美术可申请角色三视图、无人空景、道具与风格图，摄影可申请正式首尾帧、构图图和预演姿态。程序冻结参考图并按选定后端执行生图（Codex CLI 自动调用内置生图，或 Gemini/Antigravity 宿主使用内置生图后通过 `image-result --provider gemini` 入库），实际图片复制至 `role-work/集号/images/`，连同来源（`codex_image_gen` / `gemini_image_gen`）、提示词、参考版本和文件摘要送回原角色看图。美术签收整份资产清单后同步即梦；拍摄端帧仍须导演预演验收。

总导演/生图后端可通过 `--provider auto|codex|gemini`、环境变量 `SHORTDRAMA_PROVIDER` 或 `project.json` 的 `director_provider` 指定。`auto` 模式下，`role-task` 自动识别当前对话宿主（Antigravity/Gemini 或 Codex）；`role-run`、`advance --run-roles` 等子进程自动推进命令默认走 `codex`，如需改为由当前 Gemini/Antigravity 宿主接手（不拉起 `codex exec`），显式指定 `--provider gemini`、设置 `SHORTDRAMA_PROVIDER=gemini` 或在 `project.json` 配置 `"director_provider": "gemini"`。在 `gemini` 模式下，`produce` 对明确的自然语言指令（开新集、对白局修、画面局修、续做）仍按本地规则自动路由；意图模糊时直接返回 `clarify` 请创作者明确范围，不调用外部模型。遇到生图结果不确定，工单保留原编号，重启后优先读回原结果。找回原图或提交宿主生成图时可运行 `image-result --job 工单编号 --file 原图.png [--provider gemini|codex] --note "来源说明"`（未传 `--provider` 时沿用原工单后端或记为 `supplied_image_result`，不按终端环境猜测）；核实原任务没有可用结果后可用 `--retry --note "核对依据"` 再尝试。以上命令前均指定项目目录与集号。即梦视频生成继续使用该项目既有授权和积分预算。

### 美术定稿后同步到即梦

新集在美术指导交付定稿后，自动把每个版本的参考图同步到目标短剧画布。人物主图上角色卡，空景主图上场景卡，道具、画风及补充视图上图片卡。全部选用图回读通过后，摄影工单才给出 `canvas_assets` 和可打开的 `canvas_receipt`。提交镜头表前还会检查画布卡是否被换图。

在作品目录沿用 `.jimeng/config.json` 的画布绑定，或在短剧项目 `project.json` 配置十进制字符串 `canvas_project_id`、`team_id`（个人空间为 `"0"`）。上传与绑卡使用已定稿图片，视频生成沿用原报价和授权。独立本地工作流可设置 `"asset_sync": "local"`，示例项目保持离线。复用已有卡时可在资产项填 `canvas_keys`，按 `files` 顺序列出旧卡的精确 key。

资源处理中可用 `advance --watch` 等待。需要重查时运行 `PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 sync-assets`。若网页上改了已确认的卡，先核对差异；需要美术重新定版时，用 `sync-assets --revise "具体修订原因"` 返回美术。已签收的回执保存在 `role-work/集号/canvas-assets/`。[同步与交接规格](docs/workflow/workflow-execution-spec.md#定稿视觉资产同步)

### 分镜提交后逐镜预演验收

即梦短剧画布的角色工作流会按 `edit_order` 排 9 格或 18 格审阅板，标出镜号与版本。摄影可在镜头表写 `"previs":{"still":"frames/S01.png","motion_check":"看清放杯后手离开杯沿","poses":["frames/lift.png","frames/touch.png","frames/release.png"]}`。日常静镜可直接用已有静帧。有动作疑点时按计划时长合成 GIF，也可提供已制作的 `previs.gif`。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 advance --watch --run-roles
```

导演收到宫格、格位、定稿资产、当前正式首尾帧和相关 GIF。通过的镜头进入建节点与报价；需补预演的单镜退给摄影，需改分镜或正式端帧的退修会要求新的镜头版本。接续镜等待前镜实片的选用剪点，独立镜头可先行。已有在途任务按原号恢复。授权仍按原镜头范围与额度检查。

可用 `role-task --shot 镜号@版本` 查看指定待审镜头，手工审阅后用 `role-submit director --task-id 工单号 --file 决定.json --note "可见的动作依据"` 提交。决定 JSON 含 `shot`、`decision`（`approve` 或 `revise`），换分镜或正式端帧时在退修决定加 `"revise_shot":true`。审阅板、动态预演与历史回执保存在 `role-work/集号/previs/`。

### 预演通过后自动建视频节点

短剧画布项目在导演逐镜预演放行后，按就绪的 `shot_id@revision` 建视频节点。工作流回读节点身份、模型、提示词、参数、参考顺序与端帧资源，再取得逐镜报价。未获生成授权也能完成这一步。实际生成沿用项目原有的镜头范围、积分上限、在途占用与并发限制。

普通参考镜头填写 `asset_ids` 和 `video_request`，系统会按已核验的美术回执绑定主图。镜头有正式首尾帧时，可在镜头项这样填写：

```json
{
  "asset_ids": ["茶客@v01", "窗@v02"],
  "references": [
    {"file": "frames/S01-start.png", "usage": "firstFrame"},
    {"file": "frames/S01-end.png", "usage": "lastFrame"}
  ],
  "video_request": {
    "modelId": "seedance2.0_fast_vision", "prompt": "杯底放稳后松手。",
    "duration": 4, "resolution": "720p", "ratio": "9:16", "generateAudio": false
  },
  "schedule": {"assets_ready": true, "after": []}
}
```

模型与参数按当次实际目录选用。即梦的普通参考模式支持别名，端帧模式按首帧、可选尾帧绑定，端帧所依据的美术版本另存入回执。直接承接已审前镜或前集定稿末帧时，在对应 `frame` 依赖下留空首帧，可单独给目标尾帧。`advance` 会在该剪点通过后绑定实帧；换场的 `state` 依赖只检查已审状态。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 sync-video-nodes
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 advance
```

`sync-video-nodes` 可单独续建或刷新报价。回执在 `role-work/集号/video-nodes/`，记录每镜的节点号、实际参数、引用来源和报价。遇到网页配置变更时先核对原卡；需要换版本时可用 `sync-video-nodes --revise "受影响镜号和原因"` 返回摄影。[执行规格](docs/workflow/workflow-execution-spec.md#镜头视频节点与报价)

### 即梦出片后自动审片与接续

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 advance --watch --run-roles
```

程序按提交时保存的节点、线程和运行号续查即梦。成功后将实片下载到 `outputs/镜号@版本/`，完整解码、计帧并核对文件哈希，再把候选文件、原任务号、验收点和前镜证据交给审片员。若仅账单待结算，后续按原任务单独查账。`--watch` 单用时会在需要人审片处交回工单。

审片通过填源片零基半开范围。例如保留 `[0,168)` 时，取第 167 帧接后镜。同场 `frame` 依赖按已审剪点放行，`state` 依赖沿用后镜独立首帧。退回会保存具体镜头版本、源片、问题帧段和原因，摄影收到定向返修单。其余独立镜头沿用当前已验镜头表、授权和并发名额继续跑。返修版重新报价，只有覆盖它的授权才允许生成。

### 已审镜头到整集精剪

常规工单在剪辑交付 JSON 顶层填写 `cards` 和可选的 `dialogue_style`，按实际精剪时钟制作独立带字版。只有已有历史连剪、缺正式分镜且没有六角色工单时，才走 [conform 拆镜](docs/guides/即梦双平台制作与交付.md#局修与历史连剪)。旧式合并镜号可在 `summary` 中只读查阅，标记为 `legacy` 的记录不能直接排拍。

通过 [assemble --cards](docs/guides/即梦双平台制作与交付.md#带字版与锁版) 登记的带字候选存入 `out/集号/candidate-摘要/`。审片及创作者整集确认后，`pin-final` 归档到 `out/集号/final-版本/`。用 `verify-final` 核实成片及附件，`handoff` 查看实际末帧与片末状态。

新集运行 `advance --watch --run-roles` 时，单镜验收完毕先生成粗剪审片包，剪辑师收到包摘要和 `edit_sources` 素材清单。剪辑师按成片顺序提交各段，程序本地渲染候选 MP4、对应 SRT 和时间线，再派给审片员。同一镜头可以剪入多次，每段可以从不同条次取画面和声音。

下面两段先用听者画面配说话人的原声，再切回说话人。镜号和底包摘要取自实际工单。源帧区间含起点、不含终点。

```json
{
  "base_manifest_sha256": "工单中的审片包摘要",
  "edit_notes": "用听者反应承接问话，切回时保留说话人的收音。",
  "timeline": {
    "episode_id": "E01",
    "cuts": [
      {"video":{"source":"S13@v01","frames":[36,48]}, "audio":{"source":"S14@v02","frames":[12,24]}, "subtitle":"你听见了吗？"},
      {"video":{"source":"S14@v02","frames":[24,36]}, "audio":"original"}
    ]
  }
}
```

`audio` 可以填另一条已审来源、`"original"` 或 `"silence"`。独立旁白按源文件采样率填 `samples`。每段字幕用 `subtitle` 指定，省略时该段无字幕。画面按实际源帧时间戳剪取，音画区间需等长到输出帧的精度。审片员可在单镜决定中用 `usable_tracks` 单独签收某段音轨或画面。补登历史条次可执行 `review-track --shot S14@v02 --track audio --start-frame 12 --end-frame 36 --note "已回听问句和收音"`，选用范围只作用于该轨。

手工交给总导演时使用 `role-submit film-editor --task-id 工单号 --file 精剪.json --note "已核对选段"`。要单独重建候选，使用 `PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 assemble --timeline 精剪.json`。导出的 `role-work/集号/fine-cuts/` 中保留视频、字幕、逐段音画来源、源帧和成片帧区间及文件摘要，交付的 `timeline.json` 可以直接传回同一命令重建。

### 定剪原声、逐句字幕与对白审片

整集剪辑师交付候选后，程序从这份 MP4 的实际混音提取语音，以本地 Faster Whisper 的词时间戳排逐句 SRT。审片工单的 `dialogue_audit` 给出识别字幕、对照报告和疑点。比对依据来自编剧已经签收的剧本快照，支持场内的 `角色：台词` 和 `**角色**　台词`。出场表、说话人和本集定稿角色资产提供人名，也可在 `project.json` 的 `dialogue_names` 数组补充对白中提到的姓名或称呼。

审片员可先打开 `review.md`，逐行查看定稿原句、识别结果、回听时码和涉及的人名。`heard.srt` 保留识别原文。`dialogue.json` 保存候选与剧本的 SHA-256、每句所用声轨时间、说话人的剧本署名和逐字差异。漏句给相邻原声的回听范围；实际识别不到的台词不会取得虚构的时间码。错词、人名差异、多说的句子及共用一个识别时段的多句对白分别标记。可用 ICU 的 `uconv` 时会统一简繁作比较，导出的原始识别文字照录。

审片员对照原声逐条回复。确认是识别错误时交回听后的文字和实际起止毫秒；原声有误时退回剪辑；确认现场说法可用时记录依据。整集通过会输出独立的校订 SRT，`pin-final` 把它和对应报告登记在同一成片版本。剪辑时间线上原有的字幕可供对照。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 advance --watch --run-roles
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 dialogue-audit
# 对已归档的实片和指定定稿剧本单独生成审阅材料
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 dialogue-audit --file 成片.mp4 --script 剧本.md --name 林青
```

语音识别默认使用本机已缓存的中文可用 `small` 多语模型及 `.tools/asr-venv/bin/python`。可用 `SHORTDRAMA_ASR_PYTHON` 指向已安装 `faster-whisper` 的 Python，用 `dialogue_asr_model` 配置本地模型目录或已缓存的模型名。缺少识别环境时保留已经交付的候选，补齐后运行 `advance` 可续作。处理发生在本机。[对白审片交付格式](docs/workflow/workflow-execution-spec.md#定剪对白审片)

### 本集定稿到下集开工

整集审片员在最终候选上记录人物和道具最后一次可辨的状态及证据帧。创作者执行原有的 `pin-final` 后，系统从这份 MP4 解码实际末帧，冻结成片与定稿美术文件，在 `role-work/集号/handoffs/版本/` 生成可阅读的交接单和 JSON 回执。每项可复用资产列出版本、文件摘要及已有的即梦节点与资源号。未确认的状态列为待核对。对白局修若经核实保留同一底版画面，可继承该底版的视觉交接记录。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E0005 handoff
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E0006 role-start --brief 本集简报.md
```

`E0006` 默认查找已锁版的 `E0005`，编剧和导演的工单都带 `previous_handoff`。非连续编号可指定 `--from-episode`，独立开集用 `--standalone`。开工后上集换版，已接收的剧本保有开工时的依据。后续角色可对照新版交接；尚未开始创作的空工单跟随新版。

换版时，`pin-final` 和 `overview` 列出受影响的下集和镜头。`plan.handoff_reviews` 区分直接引用旧版与经 `schedule.after` 依赖它的镜头。正常用 `advance --watch --run-roles` 交摄影复核；手动复核可执行以下命令。复核编号取该镜 `references[].token`。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E0006 review-handoff \
  --shot S01@v01 --from-episode E0005 --version v29 --token 复核编号 --note "回看新版，店员仍拿着合上的账本"
```

状态接续按实片证据确认，直接接帧需核对两份实际末帧的 SHA-256。能沿用的镜头保留原选片与报价；接点改变时摄影交新版，仅重审受影响链。历史定稿可用 `handoff --version 版本 --evidence 归档交接.json` 补录已有依据。[跨集交接与换版复核](docs/workflow/workflow-execution-spec.md#跨集交接与换版复核)

### 单镜审片、修画与复盘

在仓库根目录运行以下命令，把项目目录、集号、镜号及工单名替换为当前值。审片队列列出前镜实际剪点、原片、修订候选及受影响的后继镜。需要对照时，`--preview` 生成本地 MP4，依次播放原片和修订版，已有前镜会在每版开头播放最后一秒。返回值同时标出源片区间和播放位置。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 review-queue
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 --repair window produce --shot S05@v01 --open-only '只修第 10 秒后的窗格'
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 --repair window advance --watch --run-roles
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 review-queue --shot S05@v01 --preview window
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 review --shot S05@v01 --decision approve --use-repair window --candidate-sha256 候选哈希 --end-frame 336 --note '已核对修订段、原声与剪点'
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 episode-report
```

修画绑定当前待审条次，剪辑师交独立候选。程序比较完整帧时钟、区间外解码像素，以及原音轨和附属轨的包数据。审片员复看修订区域和同帧内应保留的内容。选用后保留原条次、修订依据与实际末帧。已审镜头沿用项目版本约定，先开新版并登记底片。选用原片可传其 `--candidate-sha256`。

动作镜头在分镜中填写 `previs.motion_check`，摄影提供关键姿势或动态预演。导演工单会附一张对照板，列出可用定稿图、已选依赖镜末帧、本镜端帧与姿势，所有格位都可回到对应原件。

`episode-report` 按生成入口列出镜头净扣、预留和待结算项，分别统计签收秒数和锁版精剪时间线中的实际音画帧。历史记录缺少到片时间、定稿或时间线签收时，对应指标留空；人工分钟另列未填停点数。每分钟净积分以当前定稿时长和本集能归属的执行账为口径。

收工或续作前可用 `PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 plan --check-canvas` 一次核对排拍、旧版本节点及当前锁版与交接单。默认 `plan` 只读本地资料。加 `--check-canvas` 后按台账中的画布、空间和节点 key 查询即梦状态，标明节点版本是否进入当前剪辑顺序，以及是否已有运行和素材。

这些入口使用 Python 标准库、FFmpeg 和 ffprobe。审片交付为 JSON、PNG 和可直接播放的 MP4，可离线查看。渲染宫格和对照片需要带 `drawtext` 的 FFmpeg，烧字幕还需要 `subtitles` 和思源黑体 SC 或 Noto Sans CJK SC。可用 `SHORTDRAMA_FFMPEG`、`SHORTDRAMA_FFPROBE` 指定可执行文件，`SHORTDRAMA_SOURCE_HAN_FONT` 指定已安装的思源黑体 SC 字体文件。

### 只修一句对白

要自动识别单句返修，在简报中另起一行写 `目标对白：店员：客人找你。`。已有定稿校订字幕且沿用原词时，系统也能从底版提取受影响的句子。缺少可定位的定稿原句时，工单标为 `brief_only`，由审片员按原简报回听确认。识别工单给目标范围及两侧各最多一秒的原声上下文，时码沿用成片时钟，校订结果标为局部字幕。总导演先从原声和字幕定位台词，在返修简报中写清角色、原句、目标读法或新句，以及两端应接上的声音。下例的 `48–72` 是底版的零基帧范围，含第 48 帧、不含第 72 帧。默认底版取该集当前定稿，尚在审片的版本可用 `--base-file` 指定。没有替换音时也可先开工单。

```bash
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 --repair line-01 role-start \
  --brief 修音说明.md --start-frame 48 --end-frame 72 --replacement-audio 修好的一句.wav
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 --episode E01 --repair line-01 advance
```

剪辑师可以提交目标区间的替换混音，让程序生成新版 MP4，也可以交独立完成的候选。审片员核对目标台词、前后接点和保留画面。退修只回到剪辑；通过后仍由创作者用同一 `--repair line-01` 执行 `pin-final` 选版。每笔返修分别留存底版摘要、区间、候选与验收记录，原集可同时保有自己的制作进度。涉及改剧情、重拍口型或改烧录字幕时，总导演重新界定修改范围。[局部返修交付格式](docs/workflow/workflow-execution-spec.md#对白返修工单)

### 排拍与生成

`shortdrama pipeline` 从磁盘读取制作进度。一次 `advance` 会续查本集原任务、计算新就绪镜头、在已有授权内提交，或在全镜通过后合成内部审片包。加 `--watch` 会在平台运行期间轮询，等到需要审片、补材料或核对受理情况时交回控制。进程退出后可用同一命令继续。技术检查、单镜选用和整集定稿各有记录。

本集有已授权的就绪镜头、并发名额被其他集占满时，`advance` 会按原任务号续查占位项。仍在运行时返回 `poll` 和 `capacity_blockers`，列出占位的镜头版本；`--watch` 会继续等待，名额可用后自动提交本集镜头。需要核对受理回执时返回 `check_original`，保留该项预算占用。

| 制作操作 | 命令 | 会得到什么 |
|---|---|---|
| 项目交接 | `overview` | 已确认的分集版本、文件和实际末帧，待审包、原任务号、各生成入口的净扣与占用 |
| 恢复原任务 | `resume` | 含全能画布独立批次。逐项查询原提交号，可下载和登记结果，不重复生成。 |
| 登记全能画布净扣 | `settle-canvas --batch 批次键 --file ledger.json` | 独立单镜改用 `--shot 镜号@版本`。只导入[逐项最终账单](docs/guides/即梦双平台制作与交付.md#恢复和结算)，预扣不充当净扣。 |
| 查单镜积分 | `audit-credits --shot E01-SC01-SH001@v01` | 按原空间、画布、线程和运行号查本人账单，列出预扣、扣除与退还。默认查提交日（东八区），可用 `--date YYYY-MM-DD` 改查日期。此查询只读。 |
| 从剧本开集 | `prepare --script story/E01.md` | 按时长预算生成 `shots/E01.json` 草稿。导演补景别、机位、提示词、素材引用与验收点，登记已就绪资产和接镜依据 |
| 离线诊断 | `doctor` | 查看在剪版本、待审素材、依赖影响范围、轨道回执与锁版文件校验。无镜头表的存档集只核对成片文件 |
| 接管历史素材 | `adopt --dry-run`、`adopt` | 预检或导入同版本选用素材。可用 `--manifest 文件` 指定其他已核实的原件。只登记候选 |
| 看排拍顺序 | `plan` | 逐镜列出可拍项、等待对象、在途任务及待复查原因。拍摄顺序可与剪辑顺序不同 |
| 自动推进 | `advance --watch` | 恢复、排拍、授权内提交、审片交接和合成。也可单独使用 `dispatch`、`resume` 或 `assemble` |
| 登记实片审阅 | `review --shot E01-SC01-SH001@v01 --decision approve --end-frame 96 --note "已回看动作和收音"` | 绑定实际候选文件、选用帧段及末帧。退回用 `revise` 作决定，再用 `shortdrama production revise` 建新版本 |
| 核验整集 | `verify-final` | 只读核对当前定稿的分镜版本、源文件 SHA-256、源帧和成片帧段。失败时列出缺项或冲突 |
| 锁定整集 | `pin-final --version v01 --file out/final.mp4 --note "创作者已确认"` | 复核终剪使用的源件、帧段和审片结果，通过后登记成片校验值、实测时长、帧数和实际末帧 |

### 从已有素材继续

先运行 `PYTHONPATH=src python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 doctor`。沿用同一组全局参数运行下列子命令。

1. `adopt --dry-run` 仅读取当前剪辑顺序中的选用记录。已登记原片、旧版选用分别列为 `already_registered`、`different_revision`。若原片尚未选用，可指定 `adopt --dry-run --manifest intake.json`。清单示例如下，文件路径相对作品根目录，填写真实 SHA-256。
2. 核对清单和预检结果后去掉 `--dry-run`。程序在项目锁内重新校验，复制原片、运行离线视觉检查，整批写入一次台账。文件冲突、未对账任务和已锁版集禁止接管。失败可能留下未登记的缓存或副本。重复导入同一来源不会重新登记。
3. 运行 `doctor`、`review-queue`，沿依赖顺序审阅候选和剪点。已有选用不授予审片通过。缺少上游审片时先补齐实际依据，不从旧版推断新版本。接管本身不提交生成任务、不变更授权。继续自动推进前核对已有授权范围。

```json
{
  "project_id": "demo-work",
  "episode_id": "E01",
  "candidates": {
    "E01-SC01-SH001@v01": {
      "file": "outputs/take.mp4",
      "sha256": "替换为原件的完整校验值"
    }
  }
}
```

未锁版集只修音时，可用 `review-track --shot E01-SC01-SH001@v01 --track audio --audio-repair media/new-voice.mp4 --start-frame 0 --end-frame 48 --note "已逐句对照画面回听"`。整条解码画面与时间必须匹配已审原片，范围不得超出原审片段。用返回的 `source` 在精剪中引用修音版，原片与接续末帧不变。已锁版集继续走原有独立返修流程。

以下示例在新作品目录中从分集剧本开集。两个参数都放在子命令前，`--project-dir` 指向作品根目录，`--episode` 选该项目的一集。

```bash
mkdir -p projects/demo-work/story
cp examples/project-input.json projects/demo-work/project.json
# 将分集剧本写入 projects/demo-work/story/E01.md 后执行：
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 prepare --script story/E01.md
PYTHONPATH=src python3 -m shortdrama pipeline --project-dir projects/demo-work --episode E01 plan
```

场次和镜头时长来自剧本，`prepare` 输出待完善的拍摄表。独立镜头经素材和预演验收后填 `"schedule": {"assets_ready": true, "after": []}`。接续镜头可以这样写：

```json
"schedule": {
  "assets_ready": true,
  "after": [
    {"shot": "E01-SC01-SH001@v01", "kind": "frame", "check": "从前镜放稳杯子的实际剪点接入"}
  ]
}
```

`frame` 校验后镜首个本地参考与已审尾帧的 SHA-256。裁切或局修过的首帧需在该依赖填 `derivation`，记录 `source_sha256`、`file_sha256` 及处理说明 `note`。换场只核对持物、朝向等状态时用 `state`。跨集可在 `schedule.from_final` 指定 `episode`、`version`、`kind` 与 `check`。前集定稿替换后，沿用旧引用的镜头会显示待查。稿件与参考文件发生变化时，已审决定绑定到原版本。

本地或网页生成素材通过 `PYTHONPATH=src python3 -m shortdrama production --project-dir 项目 --episode E01 import --kind video --shot 镜号 --revision v01 --file 原片 --source 来源` 导入。审片范围从零开始，入点包含、出点不包含。同一项目的分集共用状态和预算，使用全项目唯一的镜号。`--episode` 适用于 `pipeline` / `production` / `workflow` 三个入口，省略时镜头表沿用根目录 `shots.json`。[执行与恢复规格](docs/workflow/workflow-execution-spec.md#项目级调度与恢复)

## 仓库目录结构与本地作品规范

```text
shortdrama/
├── pyproject.toml                  # 包配置、CLI 入口与 ruff 规则
├── .agents/skills/                 # 六个角色 Skill
├── src/shortdrama/
│   ├── paths.py                    # 仓库根、.tools/ 与 Skill 路径收口
│   ├── core/                       # workflow.py（平台与锁）, production.py（本地媒体）
│   ├── platform/                   # novel_batch, canvas_assets, canvas_video, image_jobs
│   ├── media/                      # finecut, shot_previs, shot_edits, dialogue_*
│   └── orchestration/              # pipeline, role_flow, intake, episode_handoff, review_queue
├── tests/                          # unittest 自动化与真实媒体集成测试（含 tests/fixtures/）
├── docs/
│   ├── workflow/                   # 主需求与执行规格
│   ├── guides/                     # 创作准则、分镜方法论与 CLI 指南
│   ├── evidence/                   # 平台能力逐项核验与证据
│   └── dev/                        # 开发任务与环境检查
├── examples/                       # 通用 JSON 输入模板（project-input.json / episode-input.json）
└── projects/<作品标识>/             # 本地作品工作区（已被 .gitignore 忽略，不提交）
```

单个本地作品建议按以下约定组织在 `projects/<作品标识>/` 下：

- `project.json`、`README.md`、`state.json`（工具自动维护）
- `story/`（世界观、总纲与分集剧本）、`cast/`（角色三视图）、`scenes/`（空景）、`props/`（道具）
- `shots/`（分集镜头表与预演图）、`audio/`（配音、旁白与配乐）
- `role-work/`、`outputs/`、`exports/`（工具自动生成的工单快照、平台实片与导出产物）
- `out/`（创作者确认锁版的最终成片与归档交付）

## 通用创作规范

| 文件 | 用途 |
|---|---|
| [主需求 v0.8](docs/workflow/ai-short-drama-workflow.md) · [连续分集制作规划](docs/workflow/ai-short-drama-workflow.md#production-plan) | 前五集实践、按依赖排拍、并发与恢复、返工和跨集定稿的开发验收 |
| [短剧剧本创作基本准则 v1.1](docs/guides/短剧剧本创作基本准则-v1.1.md) | 借鉴元曲手法的通用剧作模块；具体题材与制作约束在实际项目中补充 |
| [短剧分镜方法论](docs/guides/短剧分镜方法论.md) | 从场戏、节拍、戏眼到镜头、平台片段与预演；包含《促织》护虫场景验证入口 |

## 制作工具与平台核验

| 工具 | 入口和用途 |
| --- | --- |
| [`shortdrama pipeline`](src/shortdrama/orchestration/pipeline.py) | 项目级编排、角色工单、按依赖排拍、审片队列与跨集交接。 |
| [`shortdrama production`](src/shortdrama/core/production.py) | 本地导入、时码核算、分镜导出、预演、粗剪、检查和打包。 |
| [`shortdrama workflow`](src/shortdrama/core/workflow.py) | 按镜头表处理平台适配、预算、提交、恢复和选用。 |
| 即梦短剧 CLI | 本机命令 `jimeng-novel`，2026-12-25 核验为 **1.0.24**，配套 Skill 为 `jimeng-drama`。[命令与检查](#即梦短剧-cli当前入口) |
| 即梦全能画布 CLI | 项目内命令 `.tools/bin/dreamina-canvas`，2026-12-25 核验为 **1.6.1**。[命令与检查](#即梦画布-cli当前入口) |

本地制作工具使用 Python 3.9+ 标准库。媒体处理需要 `ffmpeg` 和 `ffprobe`，macOS 临时旁白使用系统 `say`。

| 文件 | 用途 |
| --- | --- |
| [即梦画布与导演台指南摘要](docs/guides/即梦短剧工作室-画布与导演台指南摘要.md) | 画布、剧本助手、故事板、智能预演、3D 排演及后期的阅读要点与项目应用 |
| [即梦网页与 CLI 逐项核验](docs/evidence/即梦网页功能与CLI逐项核验-2026-10-31.md) | CLI 1.2.0 的接口覆盖、项目标识边界与下载／导演台本地渲染实测 |
| [开发任务](docs/dev/development-tasks.md) | 已完成的本地功能与平台待验证项 |
| [执行规格](docs/workflow/workflow-execution-spec.md) | 输入、媒体、恢复和交付约定 |
| [环境检查](docs/dev/environment-check.md) | 工具版本与限制 |

## 本地快速预演流程

通用输入模板在 `examples/`（[project-input.json](examples/project-input.json)、[episode-input.json](examples/episode-input.json)），本地作品建议放在 `projects/<作品标识>/`。在仓库根目录执行：

```bash
mkdir -p projects/demo-work
cp examples/project-input.json projects/demo-work/project.json
cp examples/episode-input.json projects/demo-work/shots.json
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work import --kind image --file /absolute/path/first-frame.png --source "首帧图"
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work narrate
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work storyboard
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work render --mode preview
```

每次导出都会返回一个新的目录，不覆盖旧版。`example_only=true`只阻止平台保存和生成，不阻止本地制作。

`preview`是静态分镜预演，用来验证顺序、时长和音轨。默认输出720×1280、24fps；可用 `--size 1280x720 --fps 24` 改为横屏。保持图片比例并补边，不自动裁切。临时旁白使用系统已安装的Tingting中文音色；这是预演语音，正式表演音轨可以另行导入。

## 分镜设计与镜头顺序

### 从整集时长推算剧本和分镜

在作品的 `project.json` 设置 `episode_target_seconds` 与 `fps`。例如 90 秒、24 fps。编剧给转折、对白、走位和反应分配相对份量，工具将整集分到场，再把每场分到已设计的镜头，返回全片连续的入出帧与每镜建议的 `planned_edit_seconds`。镜头数量取决于剧本节拍。试改时长可用 `--target-seconds`。

```bash
PYTHONPATH=src python3 -m shortdrama production --project-dir 项目目录 timing --script story/E01.md
PYTHONPATH=src python3 -m shortdrama production --project-dir 项目目录 timing --script story/E01.md --target-seconds 75
```

新剧本可用 `## [2] 进门问话`、`## [3] 得知来意` 给场次分配权重，已有剧本可直接使用从 00:00 开始连续的 `## 00:00–00:16 门前` 场次标题。同一剧本选用一种标题写法。场下可加一行 `分镜节拍：2 推开门｜3 站定问话`，数值均为正整数相对权重。跳过镜头拆分时仅计算该场预算。目标时长以整秒填写，脚本路径相对作品目录。输出为只读 JSON，帧区间左闭右开。导演在读本或有声预演后将选用秒数写入镜头表。`storyboard` 会列出实际排镜总时长与目标相差的帧数。视频生成档位及定稿文件另行核对。

### 导出分镜

Agent先按主需求第6节拆解故事、设计镜头，再填写 `shots.json`。`storyboard`检查必要字段并导出 `storyboard.md/csv`、`prompts.md`、逐镜头 `subtitles.srt` 和输入快照。它不调用大模型，不自动判断故事是否好看或接镜是否合理。

每镜头使用 `shot_id` / `revision`，填写 `narrative_goal`、`framing`、`action`、`camera`、`image_prompt`、`video_request.prompt`、`planned_edit_seconds`、`acceptance`。可补充 `continuity_in/out`、`audio.text/file/voice`、`subtitle`、`edit_in_seconds`。

`edit_order`是有序的 `shot_id@revision` 列表，每个镜头只列一个版本。没有该字段时沿用shots列表顺序，但不允许同时拼入同一镜头的多个候选。完整结构可参考 [episode-input.json](examples/episode-input.json)。

## 网页生成的视频也能进入流程

从即梦、ComfyUI或其他工具下载文件后导入：

```bash
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work import --kind video --shot E01-SC01-SH001 --revision v01 --file /absolute/path/clip.mp4 --source "即梦网页手动生成"
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work select --shot E01-SC01-SH001 --revision v01 --note "已播放检查并选用"
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work render --mode rough-cut
```

- 导入时实际探测并完整解码，复制进项目，保存来源、校验值和版本，不编造平台资源ID。手动生成费用标为unknown。
- 图片导入替换该镜头的首帧槽位，保留其余参考；已绑定生成操作的版本需先新建版本。
- 视频先导入再显式选用；新候选不会自动替换选用。所有需要视频的镜头必须选齐，缺失时停止。
- 粗剪按 `edit_order` 拼接，默认从视频第0秒取 `planned_edit_seconds`，可用 `edit_in_seconds` 改起点；不足长度会报错。
- 用 `import --kind audio --file ... --source ...` 导入正式音轨。有独立音轨时替换该镜头的原视频声音，没有时保留原声音；无声音的镜头补静音。旁白太长会报错，不静默截断。
- 可加 `render ... --music /absolute/path/music.wav --music-volume 0.15`，背景音乐循环铺满，保留已有音轨。
- 字幕是逐镜头时间段的SRT侧车文件，不自动逐字对齐、不烧录进画面；可导入剪映精调。
- 明确采用静帧的镜头设置 `render_mode: "still"`，粗剪时可与动态镜头混合。静帧保持固定画面。

## 返工与交付

```bash
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work revise --shot E01-SC01-SH001 --revision v01 --to v02
PYTHONPATH=src python3 -m shortdrama production --project-dir projects/demo-work package --render-dir /absolute/path/to/exports/preview-xxxx
PYTHONPATH=src python3 -m shortdrama production inspect --file /absolute/path/video.mp4
PYTHONPATH=src python3 -m shortdrama production inspect --file /absolute/path/final.mp4 --exact-duration 60 --expected-frames 1440 \
  --keep-audio-from /absolute/path/locked-cut.mp4
PYTHONPATH=src python3 -m shortdrama production audit --kind comic /absolute/path/episode01.mp4 /absolute/path/episode02.mp4
```

`revise`保留原版本与原选用。Agent修改新版本后，明确更新 `edit_order`；视频仍须选用新版本。

`package`导出已验证的MP4、SRT、分镜、提示词、来源与校验清单。所有包均标为内部审阅包；技术检查不等于内容审核通过。已验证视频或字幕、分镜被改动时停止打包。

`inspect`还可验收单集导出，核对实际容器与流结束时间以及解码帧数。最多 60 秒可用 `--max-duration 60`，只修音时可用 `--keep-video-from` 核对底版画面。检查失败返回退出码 2。[最终导出技术验收](docs/workflow/workflow-execution-spec.md#最终导出技术验收)

`audit`按用户提供的手册检查**实际文件**：重复文件、文件大小、逐集时长；漫剧首次上传/整剧累计至少1200秒、单集至少30秒。默认制作金额低于30万元，单集不超过600秒；`--high-budget`为30万元及以上，单集须短于1200秒。真人短剧使用 `--kind live`，每集不超过180秒，不套用漫剧20分钟门槛。问题返回退出码2。3GB按保守的3,000,000,000字节检查；正式发布前仍需核对当时的平台规则和材料。

## 即梦画布 CLI：当前入口

当前独立工具为 `.tools/bin/dreamina-canvas` **1.6.1**（public / cn）。先查实际版本、命令契约、认证与模型目录：

```bash
.tools/bin/dreamina-canvas --version
.tools/bin/dreamina-canvas schema
.tools/bin/dreamina-canvas schema director
.tools/bin/dreamina-canvas auth status
.tools/bin/dreamina-canvas auth account
.tools/bin/dreamina-canvas model ls --type video
.tools/bin/dreamina-canvas voice ls --count 5
```

当前适配器支持 `canvas presets`、`create-video` 的运镜与风格参数、`upload --as-node`、`link` 和 `recreate-inspect`。复刻入口只做资格检查。实际执行和核验范围见[全能画布说明](docs/guides/即梦画布CLI-官方说明摘要.md)。

2026-12-04 已核对 1.5.1 的命令规格、3D 模型目录，以及 3D 建卡、模型上传和视频翻译的本地参数预检。1.4.2 的历史执行核验覆盖既有节点读回、报价结构及视频编辑 `--dry-run`。可确认报价、按原提交 ID 查询和下载的证据记录在相应版本条目中。[当前 CLI 说明](docs/guides/即梦画布CLI-官方说明摘要.md) · [逐项核验](docs/evidence/即梦网页功能与CLI逐项核验-2026-10-31.md)

- 2026-10-31，画布 CLI 1.2.0 核验覆盖素材下载和导演台本地截图、MP4 导出。账户余额查询、单首帧模式及显式模型配音以当前 CLI 说明及核验报告为准。
- 2026-11-06，项目内画布 CLI 与配套 Skill 升级到 1.3.0（commit `c6a5530a`），通过发行包 SHA256 校验。登录、账户和既有节点读取通过。JSON 响应使用 `schemaVersion: "2"`，新增工作流命令，完整执行兼容性待单独核对。
- 2026-11-18，画布 CLI 与配套 Skill 升级到 1.4.0（commit `68e27033`）。`shortdrama.core.workflow` 已适配数值错误码，以现有节点实测了读取、报价、按原提交 ID 和原 CLI 状态查询及下载。提交和扣费分支使用模拟回执测试。[新版能力接入](docs/workflow/ai-short-drama-workflow.md#108-新版-cli-能力接入)

常规生成按保存节点、实际报价、授权范围内确认运行、原任务查询与下载推进。只读报价不等于批准生成；不因任务超时重复提交。CLI 缺少的网页能力按项目协作约定交由用户操作，再核对结果并继续制作。

## 即梦短剧 CLI：当前入口

`jimeng-novel` **1.0.24** 供短剧目录和分集自动化调用。美术定稿后批量绑定角色、场景和道具图，镜头预演通过后按完整生成配置批量建卡，回读核对首尾帧、参考顺序和报价。`shortdrama.core.workflow` 的画布适配器使用 `dreamina-canvas`。

```bash
jimeng-novel version
jimeng-novel status
jimeng-novel schema get --command 'node create'
jimeng-novel schema get --command 'node batch'
jimeng-novel model list --type video
jimeng-novel model describe Seedance_2.6_flash
```

短剧画布沿用原团队、项目、节点和线程身份。已下载任务的待结算查询用 `query-result --no-canvas`，正常取片仍用 `node result`。在已绑定画布的短剧目录，用 `jimeng-novel node list --key "<镜头 key>" --config` 回读配置，用 `jimeng-novel credit estimate --key "<镜头 key>"` 查询报价，两项均已在 1.0.11 用既有节点复核。新版可指定 HTTPS 素材直链，并为支持的模型显式设置同步音频。用 `jimeng-novel model describe "<模型 ID>"` 查 `supportsGenerateAudio`，参数与验证范围见[短剧画布工作流](docs/workflow/ai-short-drama-workflow.md#108-新版-cli-能力接入)。

## 可灵 CLI：Kling 4.0 图生视频与全能参考

可灵 CLI 已装在 `.tools/kling`（见 [.tools/kling/README.md](.tools/kling/README.md)）。项目 `project.json` 写 `"generator": "kling"` 后，`shortdrama workflow` 的 save／quote／run／resume／select 改走可灵，另有 `element` 命令管理主体。

```json
"generation_authorization": {"approved": true, "credit_cap": "300", "scope": ["E01-SC01-SH003@v02"],
  "approval_ref": "用户在对话中同意的记录",
  "kling_credit_rate": {"image_to_video:kling-video-v4_0@720p": "按价格页填写的每秒灵感值",
                        "omni_ref_video:kling-video-v4_0@720p": "按价格页填写的每秒灵感值"}}
```

两种镜头写法：

- **关键帧图生视频**：`{"mode": "kling_i2v", "model": "kling-video-v4_0", "prompt": "...", "duration": 5, "resolution": "720p"}`。`references` 每项是本地文件加 `slot`：`first_image` 必填一张，`tail_image` 与 `keyframe_1`…`keyframe_10` 可选，合计最多10张；画幅跟随首帧。
- **全能参考**：`{"mode": "kling_omni", "model": "kling-video-v4_0", "prompt": "单一连续镜头。<<<test_character>>>按图片1……", "duration": 5, "resolution": "720p", "aspect_ratio": "9:16", "enable_audio": false, "elements": ["test_character"]}`。`references` 的 `slot` 用 `image_N`、`video_N`、`audio_N`；提示词用 `图片1`、`视频1` 指代素材，用 `<<<元素键>>>` 指代主体，提交时自动换成主体编号。按秒计费，**参考视频的时长计入计费**；该模型的智能分镜（`prefer_multi_shots`）不能关闭，单镜头请在提示词里写明“单一连续镜头”，验收时检查是否被切成多镜。我们另配对白，建议 `enable_audio: false`。

主体（角色、道具）写在项目的 `elements.json`：

```json
{"schema_version": "0.2", "elements": [{"key": "test_character", "name": "测试角色", "description": "……",
  "tags": ["角色"], "cover": "正面图.png", "secondary": ["侧面图.png"]}]}
```

`PYTHONPATH=src python3 -m shortdrama workflow --project-dir 项目 element --key test_character`（或 `--all`）创建主体：先写盘，再查主体列表；远程名称带输入内容的8位校验码（如“测试角色 #1a2b3c4d”），上次结果不确定时按这个名称找回、不会重复创建。主体图片改了就不能再绑定，需要换新的 key。标签只能取：角色、动物、道具、服饰、场景、特效、其他。

提交流程与保护：

- `save`：只在本地冻结输入和文件校验值，不联网；检查图片为 PNG/JPG、≤30MB、不超过4K、宽高比在2:5到5:2之间，提示词不超过8000字，全能参考的主体占位与 `elements` 一致。
- `quote`：按 `kling_credit_rate[工具:模型@分辨率] ×（输出时长＋参考视频时长）` 向上取整估算，并查询账户余额。可灵没有报价接口，估算以价格页为准。
- `run`：先在本地检查授权、`example_only`、主体是否已创建且未改动、预算上限（已提交和受理不确定的任务都按预留额计入）；然后读取实时 `who_am_i`，核对模型、参数取值（如1080p是否已开放）、输入槽位、主体数量与类型、素材合计上限；再查余额。全部通过后，先把 `submitting` 状态和本地编号写盘再提交；拿到 `generationId` 立即保存，再解析 `creditsConsumed`，解析失败时记 `credit_status: needs_check` 并保留预留额度。
- 提交没有拿到 `generationId`（超时、报错）时记为 `needs_check`，之后 run 和 `--all` 都不会再提交这一版本。可灵没有客户端防重编号，请先到可灵 App 的作品记录里核对。确认确实没有提交（作品记录没有、灵感值未变、CLI 报“no generation was submitted”）后，可用 `PYTHONPATH=src python3 -m shortdrama workflow reconcile --shot … --revision … --not-submitted --evidence "核对了什么"` 把它恢复为 `saved` 再提交；核对记录保存在 `reconciliations` 中。已有 `generationId` 的记录不能这样恢复。
- 提示词作为独立参数传给 CLI（`--prompt` 后跟内容），因为 kling-cli 0.2.3 的 `--prompt=…` 不能识别多行内容；提示词不能以 `--` 开头。CLI 本地报错时，`shortdrama workflow` 会带上 CLI 的错误输出（已去掉链接）。
- `resume`：只按原 `generationId` 查询并下载无水印地址到 `outputs/`，不重新提交；签名下载地址不写进状态文件。下载长度与服务端声明的 `Content-Length` 不符时不记为完成，下次 `resume` 重新下载到新文件名；服务端没声明长度时记为 `length_check: not_declared`，选用前用 `shortdrama production` 完整解码检查。
- 尚未做真实提交联调：当前账号非会员、命令行可用灵感值为0。

## 通用 dreamina 适配的状态

`shortdrama.core.workflow` 中仍保留 `generator: "jimeng"` 的通用 dreamina 兼容代码与测试。本账号曾返回通用 CLI 权限错误，当前制作使用上方的画布 CLI。兼容代码的余额检查修复不代表通用 CLI 已恢复可用，不自动回退使用。

## 验证

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -t . -v
# 单独运行工作流测试
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v tests.test_workflow
```

2026-11-01：51项测试，50项通过，1项因本机 FFmpeg 缺少 libass 跳过（字幕烧录）。其中17项为可灵接入测试，9项为即梦 dreamina CLI 接入测试，全部使用固定返回，不调用真实服务。即梦 `user_credit` 返回空账号（user_id 为0）时，`run` 改用用户在网页核对、写入 `generation_authorization.jimeng_balance_override`（credits、checked_at、source）的余额，并扣除此后本项目已提交的积分。

媒体集成测试需要FFmpeg/ffprobe，缺少时会明确跳过。测试包括真实混合尺寸/帧率/有声与无声视频合成、实际画面顺序、字幕时间、媒体被修改、短片/长旁白阻断、打包校验，以及CLI预算和防重复提交。平台返回样例测试不等于即梦真实联调通过。
