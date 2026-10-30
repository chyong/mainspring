#!/usr/bin/env bash
# T0-5:预拉 / 校验本地验证模型(主力 + 备用),供本机 Ollama 的 OpenAI 兼容端点(11434)使用。
#
# 用法:
#   bash scripts/pull_models.sh            # 补齐缺失模型;已存在的跳过,不重复下载
#   bash scripts/pull_models.sh --verify   # 零下载,只校验本机是否满足「≥2 对话模型」验证门槛
#
# 环境变量:
#   OLLAMA_HOST    默认 http://localhost:11434
#   OLLAMA_MODELS  空格分隔的模型清单,覆盖下方默认值(如本机已有大模型的机器)
set -euo pipefail

# 新机器补拉用的轻量清单(8B 级,首次下载约 10GB);本机若已有更大模型会被 have() 直接跳过。
: "${OLLAMA_MODELS:=qwen3:8b llama3.1:8b deepseek-r1:1.5b}"
# 角色说明:主力=中文+工具调用 / 备用=通用(降级演练 T3-3) / reasoning=轻量 thinking 冒烟
read -ra MODELS <<< "$OLLAMA_MODELS"

: "${OLLAMA_HOST:=http://localhost:11434}"
export OLLAMA_HOST

# 本机已装模型名清单(去表头与空行)
installed() {
  ollama list 2>/dev/null | awk 'NR>1 && NF>0 {print $1}'
}

have() {
  installed | grep -qx "$1"
}

# 可作对话(非 embedding)的模型数:验证门槛只看能跑 chat 的模型
chat_model_count() {
  installed | grep -viE 'embedding|bge-' | grep -c . || true
}

if [ "${1:-}" = "--verify" ]; then
  echo "==> 校验模式(不下载)"
  count=$(chat_model_count)
  echo "==> 本机对话模型数:$count"
  installed | sed 's/^/    - /'
  if [ "$count" -ge 2 ]; then
    echo "==> PASS:满足「主力 + 备用 ≥2」,OpenAI 兼容端点 http://localhost:11434/v1 可直接直连"
    exit 0
  fi
  echo "==> FAIL:对话模型不足 2 个;请去掉 --verify 运行本脚本补齐" >&2
  exit 1
fi

for m in "${MODELS[@]}"; do
  if have "$m"; then
    echo "==> ollama pull $m  已存在,跳过"
    continue
  fi
  echo "==> ollama pull $m"
  ollama pull "$m"
done

echo "==> 当前模型清单"
ollama list
echo "==> 对话模型数:$(chat_model_count)(需 ≥2)"
