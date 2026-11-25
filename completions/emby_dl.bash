# bash completion for emby_dl / emby-dl
_emby_dl_completions() {
    local cur prev words cword
    _init_completion || return

    local commands="download queue plan status verify watch dataset search list config cache auth login doctor init mirror"
    local global_opts="--config -c --downloads-dir --json --version -h --help"

    local cmd=""
    local cmd_index=0
    local i
    for ((i=1; i < cword; i++)); do
        local word="${words[i]}"
        if [[ "$word" != -* ]]; then
            case " $commands " in
                *" $word "*)
                    cmd="$word"
                    cmd_index=$i
                    break
                    ;;
            esac
        fi
    done

    if [[ -z "$cmd" ]]; then
        if [[ "$cur" == -* ]]; then
            COMPREPLY=($(compgen -W "$global_opts" -- "$cur"))
        else
            COMPREPLY=($(compgen -W "$commands" -- "$cur"))
        fi
        return 0
    fi

    case "$prev" in
        --config|-c|--downloads-dir)
            _filedir
            return 0
            ;;
        --progress)
            COMPREPLY=($(compgen -W "auto plain json none" -- "$cur"))
            return 0
            ;;
        --source)
            COMPREPLY=($(compgen -W "1 2 3 max" -- "$cur"))
            return 0
            ;;
        --mode)
            COMPREPLY=($(compgen -W "hls direct" -- "$cur"))
            return 0
            ;;
    esac

    case "$cmd" in
        download)
            COMPREPLY=($(compgen -W "--file -f --series --series-id --source --include-specials --progress --notify --webhook --mirror --no-mirror-switch --json" -- "$cur"))
            ;;
        queue)
            COMPREPLY=($(compgen -W "add list run clear remove plan --file -f --series-id --source --include-specials --progress --notify --webhook --mirror --no-mirror-switch --json" -- "$cur"))
            ;;
        plan)
            COMPREPLY=($(compgen -W "--file -f --series --series-id --source --include-specials --mirror --no-mirror-switch --json" -- "$cur"))
            ;;
        status)
            COMPREPLY=($(compgen -W "--json" -- "$cur"))
            ;;
        verify)
            COMPREPLY=($(compgen -W "--series-id --fix --progress --json" -- "$cur"))
            ;;
        watch)
            COMPREPLY=($(compgen -W "--series-id --source --include-specials --interval --once --notify --webhook --progress --mirror --no-mirror-switch --json" -- "$cur"))
            ;;
        dataset)
            COMPREPLY=($(compgen -W "--stats --rebuild --prune --check --sync --dedupe --json" -- "$cur"))
            ;;
        search)
            COMPREPLY=($(compgen -W "--limit --json" -- "$cur"))
            ;;
        list)
            COMPREPLY=($(compgen -W "--series-id --json" -- "$cur"))
            ;;
        config)
            COMPREPLY=($(compgen -W "--json" -- "$cur"))
            ;;
        cache)
            COMPREPLY=($(compgen -W "list clear --json" -- "$cur"))
            ;;
        auth)
            COMPREPLY=($(compgen -W "--reset-caps --json" -- "$cur"))
            ;;
        login)
            COMPREPLY=($(compgen -W "--username --password --json" -- "$cur"))
            ;;
        doctor)
            COMPREPLY=($(compgen -W "--offline --json" -- "$cur"))
            ;;
        init)
            COMPREPLY=($(compgen -W "--server-url --username --password --json" -- "$cur"))
            ;;
        mirror)
            local mirror_actions="list add remove enable disable set-mode test default set auto status"
            local mirror_opts="--username --token --mode --priority --enabled --all --clear --item --json"
            local m_action=""
            for ((i=cmd_index+1; i < cword; i++)); do
                local w="${words[i]}"
                if [[ "$w" != -* ]]; then
                    case " $mirror_actions " in
                        *" $w "*)
                            m_action="$w"
                            break
                            ;;
                    esac
                fi
            done
            if [[ -z "$m_action" && "$cur" != -* ]]; then
                COMPREPLY=($(compgen -W "$mirror_actions" -- "$cur"))
            elif [[ "$m_action" == "set-mode" && "$cur" != -* ]]; then
                COMPREPLY=($(compgen -W "hls direct" -- "$cur"))
            else
                COMPREPLY=($(compgen -W "$mirror_opts" -- "$cur"))
            fi
            ;;
    esac
}

complete -F _emby_dl_completions emby_dl
complete -F _emby_dl_completions emby-dl
