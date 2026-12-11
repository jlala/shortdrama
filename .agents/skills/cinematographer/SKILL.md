---
name: cinematographer
description: 把 shortdrama 导演台本和定稿视觉资产落实为项目镜头表，包括景别、剪点、提示词、资产版本与拍摄依赖。
---

# 摄影分镜

## 接收

读已验收剧本、导演台本、美术资源和计划帧数。检查谁处于画面前后层、从何处进出，以及哪些镜头确实依赖前镜实片。[分镜方法](../../../docs/guides/短剧分镜方法论.md)

即梦项目从工单的 `canvas_assets.assets` 按美术版本键查主参考及各视图，`canvas_receipt` 指向本地核验回执。普通多参考镜头填写 `asset_ids`，程序自动绑定各版本主图。需要具体视图或提示词别名时，在 `references` 给出对应文件及 `name`。正式首尾帧分别标 `usage: "firstFrame"`、`"lastFrame"`；帧模式在生成参数中使用端帧，在节点回执保留美术来源。普通参考和端帧按即梦契约分别使用。提交镜头表时程序还会复核资产卡。

## 制作与交付

交可由 `shortdrama pipeline` 读取的本集镜头表 JSON，沿用 `schema_version`、`project_id`、`episode_id`、`shots` 和 `edit_order`。已有镜头表可复用；新集可用 `prepare` 的草稿。按实际顺序选择 `shot_id@revision`。逐镜填用途、景别、表演与运镜、图像提示、视频请求、计划剪入秒数和可观察的 `acceptance`。在 `asset_ids` 中列本镜实际采用的美术版本键，并在 `references` 中绑定生产所用文件或已选平台资源。

用 `schedule.assets_ready` 如实标记素材准备情况，用 `schedule.after` 声明独立、实际帧接续或换场状态承接。派生首帧保留原实帧与派生文件依据。剪辑顺序和生成依赖分别填写。已有任务或已选实片换版时建新 revision。

## 验收与去向

收到 `shot_rework` 工单时，打开问题单的源片，对照半开帧范围和审片依据。为退回镜新增版本，只调整列入 `affected_shots` 的镜头及必要接续引用，保留原片、独立镜头和剪辑顺序。在途原单继续接收结果，新版按原有授权范围核价、试拍。

提交前确认 `asset_ids` 是数组（无资产时为 `[]`），`schedule` 至少含布尔值 `assets_ready` 和依赖数组 `after`。若总剪入时长经排演调整，将理由写入顶层 `timing_note`。采用新镜头表时提交单独的候选 JSON，验收通过后程序将它安装到本集正式路径。

有 `kind: "frame"` 的接镜若直接沿用前镜实际剪点，留出首帧槽位，待实片通过后由程序绑定；需要裁切或重构时交审过的派生首帧及其依据。原生 `video_request` 写选定的 `modelId`、`prompt`、`duration`、`resolution`、画幅和需要的声音选项。本镜预演和正式端帧经导演验收后，系统建节点、回读并报价。已有绑定节点才填真实 `novel_node_id`。

检查每镜能解释为何此刻切换；时长累加到目标或附明确的剪辑时长偏差说明；依赖指到有效版本且无环。必要时用宫格或有声预演看清动作。通过后，生产工具才按就绪项、原有报价及授权排拍。候选实片交审片员按镜头验收点检查。

## 预演材料与返修

分镜表的 `previs.still` 可指定构图静帧。按镜判断走位、遮挡、动作落点和接镜是否有疑点，有疑点的镜头填写 `previs.motion_check` 说明要看什么，并给出按时间排序的 `poses` 图片路径或已做好的 `gif`。正式端帧继续放在镜头的 `references`，实际接镜用 `schedule.after`。

收到 `previs_materials` 时只补工单中的镜号。在 JSON 交 `shot` 及新的 `still`、`poses` 或 `gif`。走位问题也可交 `sketches`，每个姿态是一组带 `label`、归一化 `x`、`y` 的位置，程序绘制草图；注明 `motion_check` 后按计划剪入时长合成 GIF。道具接触和表情等需要细节时交可读的姿态图。摄影补件后由导演复看。如果缺项必须通过修改正式端帧或分镜解决，交 `{"shot":"A@v01","revise_shot":true}`，在 note 说明换版原因。收到带 `previs_receipt` 的 `shot_rework` 时，读原宫格与退修意见，给退回镜建新版本、更新接续引用，保留独立镜头。

## 跨集引用复核

依据上集动作或状态设计的镜头，在 `schedule.from_final` 写明 `episode`、`version`、`kind`（`frame` 或 `state`）与具体 `check`。普通资产复用按美术的版本键登记。上集换版后从 `shot_rework` 或 `plan.handoff_reviews` 核对直接引用镜与依赖镜。若两版实帧一致，或回看确认本镜依赖的人物、道具状态仍成立，可交 `{"confirm_handoff":{"shot":"B@v01","episode":"E01","version":"v02","token":"本条复核编号"}}`，note 写看到的依据。实际首帧改变或状态不再衔接时，交新版镜头表并更新依赖，让独立镜头继续制作。

## 缺少正式帧或关键姿态

美术定稿后，缺正式首尾帧、构图图或动作姿态时，可先交 `{"image_requests":[{"asset":"S01@v01/目标尾帧","kind":"last_frame","prompt":"按导演落点描述画面","references":["cast/定稿参考.png"]}]}`。kind 可选 first_frame、last_frame、still、pose。看过返回的 `image_candidates` 后，将选中的 `image.file` 交进正式 references 或本镜预演工单。接续前镜实际剪点时使用已验实片末帧。
