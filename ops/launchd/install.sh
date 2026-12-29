#!/bin/sh
# 只生成 plist，输出目录交给安装人选择已启用的任务。
set -eu
umask 077
out=$(mktemp -d "${TMPDIR:-/tmp}/launchd.XXXXXXXX")
templates=$(dirname "$0")
# 先转义 XML 文本，再转义 sed 替换串，防止用户目录写错。
home=$(printf '%s\n' "$HOME" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g; s/[\\&|]/\\&/g')
render_plist() {
    sed "s/@NAME@/$1/g; s/@ARG@/$3/g; s|@HOME@|$home|g" "$templates/$2.plist" > "$out/org.mingshan.quant.$1.plist"
}
# 单独安装平仓核账，不动已启用的备份和派工。
if [ "${1:-}" = settle ]; then
    render_plist settle dispatch.template ops.settle
    printf '%s\n' "$out"
    exit 0
fi
for job in screen unlock; do render_plist "$job" "org.mingshan.quant.$job" ""; done
render_plist backup dispatch.template ops.backup
render_plist check dispatch.template ops.dispatch
render_plist junshi dispatch.template ops.dispatch.roster
render_plist yushi dispatch.template ops.dispatch.yushi
printf '%s\n' "$out"
