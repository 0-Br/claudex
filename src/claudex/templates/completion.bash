# shellcheck shell=bash
# claudex 的 bash 补全：补命令名、启动选项、级别选项与 probe 之后的模型引用，
# key set 与 login 之后的来源名，--profile 与 profile reset 之后的 profile 名，
# 以及各命令的选项。
#
# 用法：在 ~/.bashrc 里写入 eval "$(claudex completion bash)"。
#
# 来源名与 profile 名从 claudex.toml 的 [sources.<名>] 与 [profiles.<名>] 表头读出；
# 模型引用取自 claudex models 的输出：只取模型的各行，即以两个空格加
# <来源名>/ 起头的行；profile 的各行（主模型、级别、menu）以中文或级别名加空格
# 起头，不会被取到。含冒号的模型引用受 bash 的 COMP_WORDBREAKS 影响，补全到冒号
# 为止。

_claudex_config_file() {
  local base=${CLAUDEX_CONFIG_DIR:-}
  if [[ -z $base ]]; then
    if [[ ${XDG_CONFIG_HOME:-} == /* ]]; then
      base=$XDG_CONFIG_HOME/claudex
    else
      base=$HOME/.config/claudex
    fi
  fi
  printf '%s\n' "$base/claudex.toml"
}

# 配置里的来源名，一行一个
_claudex_sources() {
  local file
  file=$(_claudex_config_file)
  [[ -r $file ]] || return 0
  sed -n 's/^\[sources\.\([a-z0-9-]*\)\].*/\1/p' "$file"
}

# 配置里的 profile 名，一行一个
_claudex_profiles() {
  local file
  file=$(_claudex_config_file)
  [[ -r $file ]] || return 0
  sed -n 's/^\[profiles\.\([a-z0-9-]*\)\].*/\1/p' "$file"
}

# 清单里的模型引用，一行一个
_claudex_refs() {
  claudex models 2>/dev/null | sed -n 's/^  \([a-z0-9-]*\/[^ ]*\).*/\1/p'
}

# 动态候选按行匹配，不让 shell 展开模型名中的特殊字符。
_claudex_reply() {
  local candidate
  COMPREPLY=()
  while IFS= read -r candidate; do
    [[ -n $candidate && $candidate == "$2"* ]] || continue
    printf -v candidate '%q' "$candidate"
    COMPREPLY+=("$candidate")
  done <<<"${1// /$'\n'}"
}

_claudex() {
  local cur=${COMP_WORDS[COMP_CWORD]}
  local prev=""
  if ((COMP_CWORD > 0)); then
    prev=${COMP_WORDS[COMP_CWORD - 1]}
  fi
  local commands="init models profile doctor quota probe key login gateway completion version help"
  local options="--profile --model --fable --opus --sonnet --haiku --all --fast"
  local tiers="fable opus sonnet haiku"
  local index
  for ((index = 1; index < COMP_CWORD; index++)); do
    if [[ ${COMP_WORDS[index]} == -- ]]; then
      COMPREPLY=()
      return 0
    fi
  done
  case $prev in
    --profile)
      _claudex_reply "$(_claudex_profiles)" "$cur"
      return 0
      ;;
    --model)
      _claudex_reply "$tiers $(_claudex_refs)" "$cur"
      return 0
      ;;
    --fable | --opus | --sonnet | --haiku | --all)
      _claudex_reply "$(_claudex_refs)" "$cur"
      return 0
      ;;
  esac
  if ((COMP_CWORD == 1)); then
    _claudex_reply "$commands $options -- --help --version" "$cur"
    return 0
  fi
  case ${COMP_WORDS[1]} in
    key)
      if ((COMP_CWORD == 2)); then
        _claudex_reply "set" "$cur"
      elif ((COMP_CWORD == 3)); then
        _claudex_reply "$(_claudex_sources)" "$cur"
      fi
      ;;
    login)
      if ((COMP_CWORD == 2)); then
        _claudex_reply "$(_claudex_sources)" "$cur"
      fi
      ;;
    profile)
      if ((COMP_CWORD == 2)); then
        _claudex_reply "reset" "$cur"
      elif ((COMP_CWORD == 3)); then
        _claudex_reply "$(_claudex_profiles) --all" "$cur"
      fi
      ;;
    gateway)
      if ((COMP_CWORD == 2)); then
        _claudex_reply "start stop restart status install" "$cur"
      elif [[ ${COMP_WORDS[2]} == stop || ${COMP_WORDS[2]} == restart ]]; then
        _claudex_reply "--yes" "$cur"
      fi
      ;;
    completion)
      if ((COMP_CWORD == 2)); then
        _claudex_reply "bash" "$cur"
      fi
      ;;
    models)
      _claudex_reply "$(_claudex_sources) --profile --upstream --refresh --json" "$cur"
      ;;
    doctor)
      _claudex_reply "--fix --json" "$cur"
      ;;
    quota)
      _claudex_reply "--refresh --json" "$cur"
      ;;
    probe)
      _claudex_reply "$(_claudex_refs)" "$cur"
      ;;
    -*)
      _claudex_reply "$options --" "$cur"
      ;;
  esac
  return 0
}

complete -F _claudex claudex
