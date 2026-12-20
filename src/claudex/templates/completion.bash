# shellcheck shell=bash
# 在 ~/.bashrc 中写入 eval "$(claudex completion bash)"。
# 命令、选项、级别与解释器由 claudex 生成。来源与 profile 按补全时的本地配置读取。

_claudex_names() {
  @PYTHON@ -I -c '
import sys
from claudex import config, paths
from claudex.output import ConfigError
try:
    loaded = config.load_config(paths.config_file())
except (OSError, ConfigError):
    sys.exit(1)
names = loaded.profiles if sys.argv[1] == "profiles" else loaded.sources
sys.stdout.write("\n".join(names))
' "$1"
}

# 只取可用模型行，略去 profile 的角色与不可用项。
_claudex_refs() {
  claudex models 2>/dev/null | sed -n 's/^  \([a-z0-9-]*\/[^ ]*\).*/\1/p'
}

# 逐项匹配字面前缀，不让 shell 展开配置或模型名。
_claudex_reply() {
  local candidate
  COMPREPLY=()
  while IFS= read -r candidate; do
    [[ -n $candidate && $candidate == "$2"* ]] || continue
    printf -v candidate '%q' "$candidate"
    COMPREPLY+=("$candidate")
  done <<<"${1// /$'\n'}"
}

# 选项尚未终止时，名称不能变成同名选项。先补分隔符，再补原名。
_claudex_positional() {
  local names=$1 cur=$2 word choices="" separator=""
  shift 2
  while IFS= read -r word; do
    if [[ $word == -* ]]; then
      separator=--
    else
      choices+=" $word"
    fi
  done <<<"$names"
  for word in "$@"; do
    [[ $'\n'$names$'\n' == *$'\n'"$word"$'\n'* ]] || choices+=" $word"
  done
  _claudex_reply "$choices $separator" "$cur"
}

_claudex() {
  local cur=${COMP_WORDS[COMP_CWORD]} prev=${COMP_WORDS[COMP_CWORD - 1]}
  local commands="@COMMANDS@" options="@OPTIONS@" tiers="@TIERS@"
  local command=${COMP_WORDS[1]} index names
  COMPREPLY=()
  if ((COMP_CWORD == 1)); then
    _claudex_reply "$commands $options -- --help --version" "$cur"
    return 0
  fi
  for ((index = 1; index < COMP_CWORD; index++)); do
    if [[ $command == models && ${COMP_WORDS[index]} == --profile ]]; then
      if ((index + 2 == COMP_CWORD)); then
        prev=""
      fi
      index=$((index + 1))
      continue
    fi
    [[ ${COMP_WORDS[index]} == -- ]] || continue
    case $command in
      profile) _claudex_reply "$(_claudex_names profiles)" "$cur" ;;
      key | login | models) _claudex_reply "$(_claudex_names sources)" "$cur" ;;
      probe) _claudex_reply "$(_claudex_refs)" "$cur" ;;
    esac
    return 0
  done
  case $prev in
    --profile)
      _claudex_reply "$(_claudex_names profiles)" "$cur"
      return 0
      ;;
    --model)
      _claudex_reply "$tiers $(_claudex_refs)" "$cur"
      return 0
      ;;
    @TIER_OPTIONS@ | --all)
      _claudex_reply "$(_claudex_refs)" "$cur"
      return 0
      ;;
  esac
  case $command in
    key | login | models)
      if [[ $command == key && $COMP_CWORD == 2 ]]; then
        _claudex_reply set "$cur"
        return 0
      fi
      names=$(_claudex_names sources) || names=""
      if [[ $command == models ]]; then
        _claudex_positional "$names" "$cur" --profile --upstream --refresh --json
      else
        _claudex_positional "$names" "$cur"
      fi
      ;;
    profile)
      if ((COMP_CWORD == 2)); then
        _claudex_reply reset "$cur"
      elif ((COMP_CWORD == 3)); then
        names=$(_claudex_names profiles) || return 0
        if [[ $'\n'$names$'\n' == *$'\n--all\n'* ]]; then
          names=$(sed '/^--all$/d' <<<"$names")
          _claudex_reply "$names --" "$cur"
        else
          _claudex_reply "$names --all" "$cur"
        fi
      fi
      ;;
    gateway)
      if ((COMP_CWORD == 2)); then
        _claudex_reply "start stop restart status install" "$cur"
      elif [[ ${COMP_WORDS[2]} == stop || ${COMP_WORDS[2]} == restart ]]; then
        _claudex_reply "--yes" "$cur"
      fi
      ;;
    completion) _claudex_reply bash "$cur" ;;
    doctor) _claudex_reply "--fix --json" "$cur" ;;
    quota) _claudex_reply "--refresh --json" "$cur" ;;
    probe) _claudex_positional "$(_claudex_refs)" "$cur" ;;
    -*) _claudex_reply "$options --" "$cur" ;;
  esac
  return 0
}

complete -F _claudex claudex
