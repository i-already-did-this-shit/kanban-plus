# kanban-plus

Tripulações ("crews") para o kanban nativo do Hermes: um nome, os profiles que fazem parte
dele, e a lista de boards que pertencem a ele.

Board no Hermes **já é** projeto: cada um tem DB próprio, diretório de workspaces próprio e
loop de dispatcher próprio. Então uma crew não cria estrutura nova — ela diz **quais boards
são dela** e **quem pode trabalhar neles**.

## O que é mecânico aqui

Dois pontos de bloqueio, nenhum deles auditoria:

1. **`pre_tool_call`** — quando o agente tenta `kanban_create` com `assignee` fora da crew
   dona daquele board, o hook **levanta exceção**. O Hermes documenta `pre_tool_call` como
   fail-closed: levantar bloqueia a chamada. É recusa, não aviso.
2. **`kanban_task_claimed`** — dispara no dispatcher, imediatamente antes de subir o worker, e
   traz `task_id` + `profile_name`. Cobre os caminhos que nenhum hook de tool vê (CLI
   `hermes kanban assign` e clique no dashboard): o card é **bloqueado** com o motivo antes de
   qualquer trabalho.

Não escreve nada no `kanban.db`: o schema é do core, e plugin que mexe nele fica a um upgrade
de distância de discordar em silêncio.

## Instalação

```bash
ln -s /mnt/work/projects/hermes-crew /opt/data/profiles/jimmy/plugins/kanban-plus
hermes plugins enable hermes-crew      # vale na próxima sessão
```

## Uso

```
/crew list
/crew board <slug>              quem trabalha neste board
/crew find <texto>              procura por nome/slug, responde em slug
/crew new payments
/crew profiles payments jimmy,reviewer
/crew boards payments default,matt
/crew can payments jimmy reviewer      # jimmy pode chamar reviewer (só nesta crew)
/crew can payments jimmy -             # limpa a aresta
/crew return payments card reviewer    # ao concluir, cria card de retorno para reviewer
/crew return payments off
/crew rm payments
```

Regras de crew, nunca de profile: o mesmo profile pode ser lead numa crew e folha em outra.
`can_call` ausente = livre como hoje; presente = allowlist estrita (quem não está nomeado não
chama ninguém). O retorno é sujeito à mesma allowlist, o que impede o laço A→B→A.

Crews ficam em `$HERMES_CREW_FILE` (padrão `~/crews.json`, 0600):

```json
{"crews": {"payments": {"profiles": ["jimmy"], "boards": ["default"]}}}
```

Um board pertence a **uma** crew; board sem crew é livre, como é hoje.

## Limite conhecido

No clique do dashboard, o bloqueio acontece no claim (antes do spawn), não no clique. Bloquear
o próprio clique exigiria mexer no dispatcher do core.

## Testes

```bash
python3 -m unittest discover -s tests -v     # 13 testes, sem Hermes
```
