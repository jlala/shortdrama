import sys

USAGE = """\
usage: shortdrama <tool> [args...]

Available tools:
  canvas       全能画布 dreamina-canvas 适配、低成本配音、下载与首帧一致性校验
  pipeline     项目级自动化编排、角色工单、排拍、审片与跨集交接
  production   本地分镜导出、媒体导入、时码核算、预演、粗剪与打包
  workflow     平台适配、预算、授权、提交、恢复与单镜状态管理

Run `shortdrama <tool> --help` for subcommand details.
From a source checkout without installing: `PYTHONPATH=src python3 -m shortdrama <tool> [args...]`.
"""


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0
    tool, rest = args[0], args[1:]
    if tool == "canvas":
        from shortdrama.platform.dreamina_canvas import main as entry

        return entry(rest)
    if tool == "pipeline":
        from shortdrama.orchestration.pipeline import main as entry

        return entry(rest)
    if tool == "production":
        from shortdrama.core.production import main as entry

        return entry(rest)
    if tool == "workflow":
        from shortdrama.core.workflow import main as entry

        return entry(rest)
    print(f"shortdrama: unknown tool {tool!r}\n\n{USAGE}", file=sys.stderr, end="")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
