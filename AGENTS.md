# Repository Guidelines

## 仓库结构与职责

本仓库包含短剧／漫剧创作资料与本地制作工具，程序负责检查、执行和记录，创作者／Agent 负责创作与质量判断。

- `src/shortdrama/` 为主包，`pyproject.toml` 声明包元数据、CLI 入口（`shortdrama` / `shortdrama-pipeline` / `shortdrama-production` / `shortdrama-workflow`）与 ruff 配置；`paths.py` 统一解析仓库根目录、`.tools/` 与 `.agents/skills/`。
- `src/shortdrama/stage_export.py` 是可选的 Blender 三维场基准导出入口，支持 Blender 后台脚本和独立 bpy 环境。
- `src/shortdrama/core/`：`workflow.py`（平台适配、预算、提交、恢复、下载与选用）、`production.py`（本地导入、旁白、分镜导出、预演、粗剪与打包）。
- `src/shortdrama/platform/`：`novel_batch.py`（短剧画布已绑定视频节点的批次执行与对账）、`canvas_assets.py`（美术定稿后的短剧画布上传、版本绑卡、回读与回执）、`canvas_video.py`（摄影分镜验收后按就绪镜头创建视频节点、回读核价与授权提交）、`image_jobs.py`（美术、摄影缺图生图工单与结果签收）。
- 全能画布建卡、批次和恢复由 `src/shortdrama/platform/dreamina_canvas.py` 处理，`canvas_ledger.py` 区分预扣、预留和净扣，`video_models.py` 按双平台模型目录校验参数。历史连剪导入与带字版交付分别见 `src/shortdrama/media/conform.py` 和 `mastering.py`。
- `src/shortdrama/media/`：`shot_previs.py`（宫格与动态预演）、`shot_edits.py`（单镜局部修画）、`finecut.py`（整集精剪与时间线重建）、`dialogue_audit.py` / `dialogue_edit.py` / `dialogue_asr.py`（定剪对白识别、审校与单句返修）。
- `src/shortdrama/orchestration/`：`pipeline.py`（自动推进、实片审阅和分集交接）、`pipeline_cli.py`（命令参数）、`scheduling.py`（按依赖排拍）、`progress.py`（分集摘要与版本索引）、`policy.py`（分集制作规范）、`migration.py`（迁移副本）、`role_flow.py`（管理 `.agents/skills/` 下六个角色工单、文件验收、版本与返修）、`intake.py`（自然语言建单与路由）、`episode_handoff.py`（跨集交接与换版复核）、`review_queue.py`（单镜待审队列与对照预览）。
- 自然语言制作请求可用 `PYTHONPATH=src python3 -m shortdrama pipeline --project-dir 项目目录 produce --brief-output "请求"` 建单并续跑，`--open-only` 只开工。美术、摄影缺图时依各自 Skill 提交生图请求并在候选返回后验收。
- 由一个总导演 Agent 按本次请求选择工序。开新集走完整六角色流程；已有定稿或候选只修一句对白时，定位原句与源帧范围，用 `--repair 工单名` 进入剪辑、审片两步。总导演每张工单只加载当前角色 Skill，以简报、定稿快照、资产与审片回执承接工作。桌面发起常规制作时使用 `produce --brief-output`，恢复已开工的集时使用 `advance --watch --run-roles --brief-output`，让同一进程处理等待与调度。桌面侧复用已启动的进程，在结果到达、状态改变或需要创作者处理时取回输出。创作者的新决定随对应简报、交付说明或返修工单登记；需要核图、试听或查看错误时，从摘要引用打开对应原件。扩大到剧情、重拍或改画面时重新界定范围。
- 单镜待审与局部修画见 `PYTHONPATH=src python3 -m shortdrama pipeline review-queue` 和 `produce --shot`，分集费用与采用范围见 `episode-report`。局修以独立候选交付，单镜选用由 `review` 登记。
- `tests/` 保存自动化测试、真实媒体集成测试及内置样例夹具（`tests/fixtures/`）；`examples/` 保存通用输入模板 JSON（`project-input.json`、`episode-input.json`）。
- `docs/` 按用途分为 `workflow/`（主需求与执行规格）、`guides/`（创作规范、分镜方法论与 CLI 指南）、`evidence/`（平台能力逐项核验及证据）和 `dev/`（开发任务与环境检查）。
- `runs/`、`.tools/`、`.cache/` 为忽略的本地运行与工具目录；具体作品仅留本地，统一遵循 `projects/<作品标识>/` 目录规范（见下方「本地作品目录规范」），既有未迁移的本地目录（如 `一笔水浒/`、`scripts/`、`assets/liaozhai/` 等）在 `.gitignore` 中保持忽略。

## 本地作品目录规范

所有具体作品（剧本、角色设定、空景、分镜、素材、导出与成片）均**仅留本地**，不纳入公共仓库提交。新开作品或整理已有作品时统一放在 `projects/<作品标识>/` 下（`<作品标识>` 建议使用小写英文或短横线标识，如 `projects/yibi-shuihu/`）：

```text
projects/<作品标识>/
├── README.md        # 作品口径、已确认版本、色板与制作记录
├── project.json     # 项目配置、fps、episode_target_seconds、平台绑定与授权
├── story/           # 世界观/改编口径（setting.md）、总纲与分集剧本（E0001.md 等）
├── cast/            # 角色定稿三视图与风格参考（按版本命名）
├── scenes/          # 无人空景与关键机位参考
├── props/           # 关键道具参考（简单作品也可并入 cast/）
├── shots/           # 分集镜头表（E0001.json 等）与预演图
├── audio/           # 配音、旁白、音效与配乐源文件
├── role-work/       # 工具自动生成：角色工单快照、生图候选、画布/节点回执、精剪与交接单
├── outputs/         # 工具自动生成：平台下载的实片与候选素材
├── exports/         # 工具自动生成：预演、粗剪、内部审阅包与技术检查产物
├── out/             # 带字候选 candidate-摘要/ 与创作者确认后的 final-版本/ 分开存放
└── state.json       # 工具维护的项目状态与台账（勿手工覆盖）
```

续作先用 `pipeline summary` 查看分集、在剪版本和锁版，再按需查 `doctor` 和 `episode-report`。新工单按项目设置冻结制作规范，旧集保持原有要求，详见[规范版本与迁移](docs/workflow/workflow-execution-spec.md#规范版本与迁移)。

迁移既有作品先运行 `pipeline migrate --to 新目录 --dry-run`。核对外部引用、未对账任务和排除项后创建独立副本，保留源项目。交接前检查副本的锁版、实际末帧和来源，禁止直接替换已签收文件内的路径或继承原项目付费授权。

## 开发命令与测试

使用 Python 3.9+ 标准库，无额外运行时依赖；媒体处理需要 FFmpeg／ffprobe，临时旁白使用 macOS `say`。从仓库根目录执行（也可在具备构建工具的环境执行 `pip install -e .` 后直接使用 `shortdrama` 命令）：

```bash
# 运行单元测试与真实媒体集成测试
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -t . -v
# 查看统一入口与本地制作命令
PYTHONPATH=src python3 -m shortdrama --help
PYTHONPATH=src python3 -m shortdrama production --help
# 查看单镜状态（将项目目录替换为实际本地作品目录）
PYTHONPATH=src python3 -m shortdrama workflow --project-dir projects/作品目录 status
# 检查实际 CLI 版本及命令契约
.tools/bin/dreamina-canvas --version
.tools/bin/dreamina-canvas schema
jimeng-novel version
# 两套 CLI 均已安装时，附加本机 schema 检查，不提交生成
PYTHONDONTWRITEBYTECODE=1 SHORTDRAMA_CHECK_CLI=1 python3 -m unittest tests.test_cli_contracts -v
```

测试使用 `unittest`，文件和方法采用 `test_*.py`、`test_*` 命名。修改执行逻辑时覆盖授权、预算、防重复提交和恢复；媒体修改检查实际画面、音轨、字幕与完整解码。平台调用使用 mock，不能视为真实联调；缺少媒体工具时报告跳过原因。未设固定覆盖率门槛。

## 代码与素材版本约定

Python 使用四空格、`snake_case` 和标准库；JSON 使用 UTF-8、两空格缩进。`pyproject.toml` 提供 `ruff` 基础配置，沿用邻近代码风格，保留原子写入与项目锁。

工具输入以 `project.json`、`shots.json` 为准，沿用现有 schema。镜头版本如 `E01-SC01-SH001@v01`，用 `edit_order` 明确剪辑顺序和版本；返工新增版本，显式选用，不覆盖旧素材。《一笔水浒》集号沿用 `E0001` 格式。

## 创作与分镜约定

开新集时，编剧交分集剧本，导演在美术开工前交[视听脚本](docs/workflow/workflow-execution-spec.md#视听脚本)。逐段连读画面、对白、声音与转场，向创作者提供回执中的 Markdown，后续岗位按同版执行。旧集补稿可单独导出，已确认实片、预演和生成授权分别沿用各自的记录。

创作、改编或评审前，先阅读并运用[短剧剧本创作基本准则 v1.1](docs/guides/短剧剧本创作基本准则-v1.1.md)；分镜参考[短剧分镜方法论](docs/guides/短剧分镜方法论.md)。区分基础要求与可选方法，不机械套用场次、对白或节奏；准则示例不自动成为作品要求。

设计、预演或验收漫剧动作镜头时，按镜头任务选用[动画的十二项基本法则](docs/guides/短剧分镜方法论.md#81-动画的十二项基本法则)，把需要读清的动作、姿态或节奏写进镜头卡，按[预演步骤](docs/workflow/ai-short-drama-workflow.md#62-预演步骤)播放检查。

剧本节奏密度、剪入与生成时长分记、同机位优先一次生成与拆段规则，以及造型约束的提示词动作转译与提交前核词，统一遵守[分镜时长、节奏密度与视频拆段](docs/workflow/ai-short-drama-workflow.md#分镜时长节奏密度与视频拆段)。

**二维与三维分开执行。** 二维作品（含《一笔水浒》）沿用定稿资产、宫格、动态预演和实际剪点接续，用 `schedule.after` 管理依赖，不要求 Blender 或补录三维快照。以下共用三维场基准要求仅适用于采用三维制作的镜组。

**三维连续分镜按连续镜组制作。** 同场且动作或对白连续的相邻镜头在开工前划为一个连续镜组，镜头表用 `schedule.group` 标组号、`schedule.stage_snapshot` 引用场基准快照（建议存 `3d/stages/<镜头>@<版本>.json`）、组内后镜用 `schedule.after` 串接前镜（`kind` 为 `frame` 或 `state`），不得各自独立摆位并行；整组共用一份场基准（同一 Blender 场景固定空景、人物世界站位、道具与动作时间轴），每镜只设相机与时间窗，切近景沿同一轴线同侧移机或换焦段。前镜实片验收选用后取实际剪点末帧作为后镜首帧/关键帧的实附参考与送拍条件，后镜才定稿与报价；程序在摄影交单、`plan` 与报价前（短剧画布 `prepare_quotes`、`workflow quote/run`）按[连续镜组共用场基准](docs/workflow/ai-short-drama-workflow.md#blender-三维预演与构图基准)自动比对快照（空景哈希、服化时段、角色/道具坐标朝向、180° 轴线），不一致即报错，回上游改基准，不用叠化、模糊等后期转场遮掩。

结合已有作品资料补充题材、时代、受众与制作条件，用户明确要求优先。开放创作先探索方向、人物和关系，再组织总纲、分集、分场、剧本与审查；区分候选与定稿。只要求某一环节时围绕该环节工作。程序不自动执行创作准则，技术检查不能代替观看、试听和叙事判断。

## 生图必须遵守定稿资产

**视觉制作第一步是定稿角色三视图和无人空景。** 未审定并同步前不得进入宫格、动态预演或正式端帧；随身关键道具相对比例口径见[预演步骤](docs/workflow/ai-short-drama-workflow.md#62-预演步骤)。

**已有定稿的角色、无人空景和关键道具，必须按本镜选用的版本制作，禁止自行改造或补设定。** 此规则适用于所有生图后端、预演、首尾帧、补拍及局修。换角度、做动作、修局部时同样执行。

1. **出图前核版。** 按本镜实际出镜名单（含配角、远景及局部入画者）、造型阶段、场景机位和道具列出版本。已绑定即梦的作品，以创作者定稿且与即梦画布当前选用资源核对一致的原图为准。核对版本键、资源 ID 和本地文件哈希。缺图、错版、画布与定稿冲突时，暂停受影响镜头，先找回原图、重新核对或交美术补齐。
2. **每次生图都要附图。** 逐张传入适用的定稿角色板、对应机位空景和道具依据。连续动作加前镜已选剪点实帧，局修加待修底图。禁止仅凭文字、记忆、预演草图或上一张生成图重画。提示词写明各图用途、固定特征和本次允许变化的内容。
3. **只改分镜授权的内容。** 可按分镜改变表情、姿势、走位、取景及有依据的物件状态。饰物显隐遵守三视图，物件大小遵守比例和透视，场景结构与方位遵守空景。新造型、新空间或现有图无法确定的关键细节，先制作独立美术候选，审定并登记后再入镜。
4. **选用前对图验收。** 原图、候选和相邻镜并排，逐人、逐景、逐物检查，在工单记录参考版本和核对结果。偏离或无法确认时退修或标待核，禁止作为后镜参考、正式端帧或送拍依据。具体检查见[生图与局修](docs/workflow/ai-short-drama-workflow.md#codex-生图优先与本地回退)。

## 视频送拍前核对实际输入

每镜先按整段出镜名单核对定稿三视图、机位空景和道具，再查模型实际收到的参考。区分美术来源和生成输入。拉远、转身、重新入画或解除遮挡后才看清的人物、道具和空间，若首帧未覆盖，禁止只凭单首帧加文字送拍。按[首尾帧、接续与试拍](docs/workflow/ai-short-drama-workflow.md#首尾帧接续与试拍)补齐并核实后再报价。

单人首帧转多人时，首尾帧之外至少补两张不同的中间帧，分别覆盖新增角色首次可辨和多人稳定同框。每张均须实附相应定稿三视图、机位空景和道具依据。分批入画、交叉或接触按动作加帧。验收后核实视频实际绑定或拆段接续方案，缺项不报价、不送拍。确需拆段时，后段须待前段实片通过并绑定实际剪点末帧后，再单独核价与取得授权。

## 视频自动视觉检查与空景接续

生成视频下载完成、导入实片或单镜修画交付后，读取[自动视觉检查](docs/workflow/workflow-execution-spec.md#自动视觉检查与空景接续)的 `visual_audit` 报告与证据图，按分镜意图复查运镜、主体和背景运动。检查不可用、跟踪不足或遮挡时补看原片，禁止把未检当通过。

每镜从定稿无人空景重新核对空间，前镜末帧仅用于动作与构图承接。大景别硬切、刚性建筑提示词、边缘结构复查及音画分离候选的画面停用规则，遵守[空景与运镜复核](docs/workflow/ai-short-drama-workflow.md#空景与运镜复核)。首帧、中间帧、生成尾帧、实际保留末帧及后镜首帧都要对照适用机位，禁止涂掉固定建筑来消除漂移。错景或无法确认时停止沿用该帧，回到最早出错位置修画、换剪点或重做端帧，复查所有已引用的下游镜头。通过时登记 `scene_note` 与剪点证据。

画面与表演合格但单句或专名读音不准时，按[检查证据](docs/workflow/ai-short-drama-workflow.md#93-agent-的检查证据)先回查连续原声，次选本集同角色清晰原声做参考音频整句合成替换，不轻易重拍整镜。

## 平台执行与人工协作

使用 `dreamina-canvas` 前读取项目内的 `.tools/skills/dreamina-canvas-cli/SKILL.md`。使用 `jimeng-novel` 整理短剧画布或处理素材时，读取已安装的 `jimeng-drama` Skill。两套 CLI 的制作入口见[新版 CLI 能力接入](docs/workflow/ai-short-drama-workflow.md#108-新版-cli-能力接入)。

按[双平台制作与交付](docs/guides/即梦双平台制作与交付.md)区分全能画布 UUID、短剧画布十进制 ID 和团队。上游选图、参考顺序或运镜预设变化时停止受影响镜头，复核后再报价。全能画布的 `creditsAmount` 是预扣快照，实际净扣以最终账单为准。已下载短剧任务仅补账时用 `query-result --no-canvas`。

区分当前 CLI 能力、历史核验记录和 `shortdrama.core.workflow` 的适配状态；升级二进制不代表脚本已兼容，也不自动回退其他平台。付费生成遵守已有授权范围、实际报价和预算；报价不等于批准生成。超时或受理不确定时核对原任务，使用原 ID 恢复，避免重复提交。

CLI 支持的步骤由 Agent 在已授权范围内执行；CLI 缺少接口而网页支持时交由用户操作，无需重新询问是否接受人工步骤。交接前备好素材、文案和参数，一次说明项目／节点、网页入口、步骤、预期结果及需保留的 ID、链接或导出文件，合并可连续完成的操作。

等待期间继续独立工作；完成后通过 CLI、网页或实际文件核对，登记选用与版本再续作。缺少接口不等于放弃功能；采用效果不同的替代方案前说明差异。

## 《一笔水浒》制作验收

制作或修改分集时使用 `$yibi-shuihu`，沿用首集验证过的 Codex 生图、即梦分段、实际尾帧接续与本地剪辑验收流程。以作品 README 的已确认版本和角色色板为准，沿用火柴人画法、片头与人物名牌；待修样片不能升级为基准。

分集剧本按百回本《水浒传》创作。先读对应回目和前后承接，保留关键事件、因果、人物关系及对白归属。可以拆集、节略和把叙述转成音画，旧总纲和待定稿的情节须按原著复核。具体口径见作品的 `story/setting.md`。

从第 6 集起，按作品 `project.json` 的 `episode_target_seconds` 编排剧情、剧本和分镜，当前为 90 秒、24 fps。沿用已有分集节拍，用 `PYTHONPATH=src python3 -m shortdrama production timing` 核算整集和逐镜预算，朗读或有声预演后再定剪辑秒数。

**视觉制作第一步是定稿角色三视图和无人空景。** 按本集出场名单核对角色的正面、侧面、背面，按场景和关键机位核对空景与道具位置。旧资产可复用已确认版本。新增或换版资产先制作、审定，再记录本地版本与即梦选用资源。三视图和空景都定稿后，才进入宫格、GIF 等画面预演及正式首尾帧制作。文字剧本、镜头任务与素材清单可先整理。

每镜按实际出场名单逐人对照定稿，覆盖主角、配角及远景人物。角色造型通过后，方可取尾帧接续、纳入成片或用作后续分集基准。

实片自审按[遮挡、接触与局修复查](docs/workflow/ai-short-drama-workflow.md#遮挡接触与局修复查)执行。人物交叉、出入遮挡和抓放道具时，逐帧检查前后两层。局修后按成片顺序连看相邻镜，从动作前查到角色或道具在下一镜重新可辨，并复查同一人物全身。

先按镜号排 9 格或 18 格审阅板，复用已有静帧，缺图画走位草图，余格留空。对进出场、连续动作或接镜有疑问的段落，按[工作流的预演步骤](docs/workflow/ai-short-drama-workflow.md#62-预演步骤)补关键姿态、做 GIF，播放核对走位、动作先后、落点和剪点。预演和局修按 [Codex 生图优先与本地回退](docs/workflow/ai-short-drama-workflow.md#codex-生图优先与本地回退)执行，沿用已选即梦参考资产。确认宫格、相关 GIF 和独立关键帧后再走即梦视频报价与生成。审图、预演、报价授权和实片验收分别登记。

预演图经制作验收才可选作正式首尾帧。补拍镜头单独准备正式首尾帧，从已选前镜实际剪点承接需要连续的动作，并按具体节点报价。进入即梦试拍后，动作落点明确或运动中容易走样的镜头优先用首尾帧。拆段接续与实片动态验收按[工作流的首尾帧规则](docs/workflow/ai-short-drama-workflow.md#首尾帧接续与试拍)执行。

武打镜头先排关键姿势并做本地预演，按[武打镜头工作流](docs/workflow/ai-short-drama-workflow.md#63-武打镜头的关键姿势与本地预演)执行。打斗镜头可在关键动作适量加局部色彩、墨线和拟声，按实片接触帧对齐，保留动作轮廓和反应时间。出手顺序、次数与后果按原著及已确认分镜核对，跨镜延续的伤势随角色位置复核。

对白返修先回查试拍的连续原声。局部音画修订按[工作流的检查证据](docs/workflow/ai-short-drama-workflow.md#93-agent-的检查证据)复核最终导出和前后接点，并登记素材来源、修改范围、验收结果和净扣积分。

带字版由剪辑交单的 `cards` 或独立 `assemble --cards` 生成。连剪确认和带字整集确认分开登记。整集确认后按确切候选执行 `pin-final`、`verify-final` 和 `handoff`。历史连剪的 `conform` 不得替代六角色工单或单镜局修验收。

整集按[定稿流程](docs/workflow/ai-short-drama-workflow.md#从试拍到整集定稿)独立交付。用 `PYTHONPATH=src python3 -m shortdrama production inspect` 核对实际时长和帧数，并在仅修画面或仅修音时分别核对保留的轨道。跨集审片单独保存，下一集从最终成片的实际末帧接续。

## 提交与文档维护

历史提交使用简短的中／英文动作描述，未统一采用 Conventional Commits。提交聚焦一项变化；PR 说明目的、影响、验证结果与未验证项，适用时附预览或截图。提交前检查 `git diff --cached`，保留已有未提交修改。

具体作品的剧本与资产仅留本地。提交工作流资料时，检查分镜、提示词、台词、节点快照、导出副本和核验记录，避免带入作品内容。遵守 `.gitignore`，本地作品、运行产物、工具或认证资料按其规则保留。

同一用途文档仅保留最新生效版本，删除被替代旧稿时同步更新引用；创作规范、操作指南、执行规格及核验报告按用途分别维护。
