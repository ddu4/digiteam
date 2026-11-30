#!/usr/bin/env bash
# test-opsterm-gate.sh: regression test for opsterm.sh's safety gate. Run after every gate edit (opsterm.sh
# regexes or team.toml [ops]):  .team/bin/test-opsterm-gate.sh
# Each case is WANT|command with WANT one of SECRET, MUTATE, ok. All cases go through one
# `opsterm.sh classify --batch` call (the same gate check `run` uses).
# The built-in cases cover the generic gate and the [ops] defaults. Team-specific cases go in
# .team/bin/gate-cases.local (same format; blank lines and # comments are skipped) and run after them.
# Prints "N/M gate cases pass"; exits 1 on any failure.
set -uo pipefail
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SH="${BASH:-bash}"
"$SH" -n "$D/opsterm.sh" || { echo "FAIL: opsterm.sh syntax"; exit 1; }
cases=() srcs=()

add_cases() {  # add_cases <source name>; reads WANT|command lines on stdin
  local line want
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"; want="${line%%|*}"; want="${want//[[:space:]]/}"
    [[ -z "$want" || "$want" == \#* ]] && continue
    [[ "$line" == *"|"* ]] && line="$want|${line#*|}" || line="$want|"
    cases[${#cases[@]}]="$line"; srcs[${#srcs[@]}]="$1"
  done
}

add_cases built-in <<'CASES'
# az: reads
ok|az account show
ok|az group list -o table
ok|az webapp show -g rg -n app --query state -o tsv
ok|az keyvault secret list --vault-name kv --query "[].{n:name,exp:attributes.expires,en:attributes.enabled}" -o table
ok|az rest --method get --url "https://management.azure.com/providers/Microsoft.Authorization/roleAssignmentScheduleInstances?api-version=2020-10-01" --query "value[].{end:properties.endDateTime}" -o table
ok|az cognitiveservices account deployment list -g rg -n acct -o table
ok|az monitor app-insights query --app x --analytics-query 'requests | take 5'
ok|az role assignment list --assignee me
# az: mutations
MUTATE|az keyvault secret set-attributes --vault-name kv --name PFX-B64 --expires 2026-11-12T00:00:00Z
MUTATE|az keyvault secret set --vault-name kv -n foo --file /tmp/x
MUTATE|az keyvault set-policy -n kv --upn x
MUTATE|az keyvault secret recover --vault-name kv -n x
MUTATE|az cognitiveservices account deployment create -g rg -n acct --deployment-name x
MUTATE|az deployment group create -g x
MUTATE|az rest --method post --url https://management.azure.com/x
MUTATE|az webapp restart -g rg -n app
MUTATE|az vm stop -g rg -n vm
# az: secret reads
SECRET|az keyvault secret show --vault-name kv -n foo
SECRET|az keyvault secret show --vault-name kv -n x --query value -o tsv
SECRET|az something --query 'value' -o tsv
SECRET|az keyvault secret set --vault-name kv -n foo --value abc
SECRET|az cognitiveservices account keys list -g rg -n acct
SECRET|az webapp config appsettings list -g rg -n app
SECRET|az containerapp secret list -g rg -n app --show-values
# kubectl: reads vs mutations
ok|kubectl --context prod-east -n shop get pods -l app=x
ok|kubectl --context prod-east -n shop logs app-0 2>&1 | grep -E 'ERROR|WARN' | tail -n 200
ok|kubectl --context prod-east -n shop logs -l app=x --prefix --tail=-1 2>&1 | tail -n 200
ok|kubectl describe pod x -n ns
ok|kubectl rollout status deployment/x -n ns
MUTATE|kubectl --context prod-east delete pod x
MUTATE|kubectl scale deployment/x --replicas=0 -n ns
MUTATE|kubectl rollout restart deployment/x -n ns
MUTATE|kubectl apply -f /tmp/x.yaml
MUTATE|kubectl get pods -o name | xargs kubectl delete
# `deploy` is a resource name for kubectl reads, but a command elsewhere
ok|kubectl get deploy -n ns
ok|kubectl get deploy
ok|kubectl --context prod-east -n shop get deploy -l app=x
ok|kubectl get -n ns deploy x -o yaml
ok|kubectl describe deploy x -n ns
ok|kubectl get deployment x -o yaml
ok|kubectl get deployments -A
ok|kubectl get pods,deploy -n ns
ok|kubectl logs deploy/x --tail 50
ok|kubectl top pod -n ns
ok|kubectl rollout status deploy x -n ns
ok|kubectl rollout history deploy/x
ok|kubectl get deploy x -n ns | grep -c Running
MUTATE|deploy --env prod
MUTATE|ls && deploy x
MUTATE|cd app; deploy
MUTATE|kubectl get deploy x; deploy y
MUTATE|kubectl get deploy x && kubectl delete deploy x
MUTATE|kubectl rollout restart deploy/x
MUTATE|kubectl rollout restart deploy x -n ns
MUTATE|kubectl rollout undo deploy x
MUTATE|gcloud app deploy
# kubectl global options before the verb are skipped to find the verb; an unparseable one is MUTATE
MUTATE|kubectl -n ns delete pod x
MUTATE|kubectl --namespace ns delete pod x
MUTATE|kubectl --namespace=ns rollout restart deploy/x
MUTATE|kubectl --context=c -n ns scale deploy/x --replicas=0
MUTATE|kubectl --context c apply -f /tmp/x.yaml
MUTATE|kubectl --kubeconfig /tmp/kc -n ns delete pod x
MUTATE|kubectl --kubeconfig=/tmp/kc drain node1
MUTATE|kubectl -v 6 delete pod x
MUTATE|kubectl -v=6 -nns cordon node1
MUTATE|kubectl --context=prod-east --namespace shop delete pod x
MUTATE|kubectl --cluster prod-east --user ops -n shop delete pod x
MUTATE|kubectl -s https://prod-east.example:6443 --request-timeout=30s rollout restart deploy/x
MUTATE|kubectl --server=https://x delete pod x
MUTATE|kubectl get pods; kubectl -n ns delete pod x
MUTATE|kubectl -n ns get deploy x; deploy y
MUTATE|bash -c "kubectl -n ns delete pod x"
MUTATE|kubectl -n ns --insecure-skip-tls-verify get pods
MUTATE|kubectl --as admin get pods
MUTATE|kubectl -f x delete pod y
MUTATE|kubectl -f /tmp/x.yaml get pods
MUTATE|kubectl -p p -a a get pods
MUTATE|kubectl -n $(cat /tmp/ns) get pods
MUTATE|kubectl -x get pods
MUTATE|kubectl --namespace
ok|kubectl -n ns get deploy
ok|kubectl -n ns get pods
ok|kubectl --context c describe pod x
ok|kubectl --context=c --namespace=ns get pods -o wide
ok|kubectl --kubeconfig /tmp/kc get nodes
ok|kubectl -v 6 get pods
ok|kubectl -nns logs app-0
ok|kubectl --cluster prod-east --user ops -n shop get pods -l app=x
ok|kubectl -s https://prod-east.example:6443 --request-timeout=30s -n shop logs app-0
ok|kubectl --server https://x get pods
ok|kubectl --request-timeout 30s --user=ops get nodes
ok|kubectl --context "prod east" -n ns rollout status deploy x
# other platform tools
MUTATE|az keyvault secret set --vault-name v --name x --file /tmp/token_x.d
MUTATE|printf 'Y\nN\nY\n' | az keyvault secret set --vault-name v --name x --file ~/.team-secrets/tokens/x.token
MUTATE|fly deploy
MUTATE|serverless deploy --stage prod
SECRET|az keyvault secret show --vault-name v --name x
# git / gh
ok|git log --oneline -5
ok|gh pr view 668 --repo example-org/example-frontend
ok|gh pr list --state open
MUTATE|git push origin HEAD:refs/heads/fix
MUTATE|gh pr merge 12 --squash
MUTATE|gh pr review 12 --approve
# environment and secret mounts
SECRET|printenv
SECRET|printenv HOME
SECRET|env
SECRET|env | grep -i tok
SECRET|ls; export
SECRET|declare -p
SECRET|export -p
SECRET|cat /proc/1/environ
SECRET|ls /var/run/secrets/kubernetes.io/serviceaccount
# secret helpers ([ops] secret_helpers + any *-token.sh) and token stores ([ops] secret_paths)
ok|ls -l ~/.team-secrets/tokens
ok|/abs/.team/bin/example-token.sh path x
ok|/abs/.team/bin/example-token.sh list
ok|x-token.sh path foo
ok|x-token.sh check foo
MUTATE|/abs/.team/bin/example-token.sh new x
MUTATE|/abs/.team/bin/example-token.sh revoke x
MUTATE|/abs/.team/bin/example-token.sh create x @someone
MUTATE|x-token.sh new foo
MUTATE|x-token.sh rotate foo
MUTATE|"$HOME/.team/bin/x-token.sh" new foo
MUTATE|bash .team/bin/x-token.sh delete foo
MUTATE|az keyvault secret set --vault-name v --name foo --file "$(x-token.sh path foo)"
SECRET|source x-token.sh
SECRET|source .team/bin/x-token.sh staging
SECRET|. ./bin/x-token.sh
SECRET|cat /tmp/token_x.d
SECRET|cat ~/.team-secrets/tokens/x.token
SECRET|cp ~/.team-secrets/tokens/x.token /tmp/y
SECRET|grep -r . ~/.team-secrets/tokens/
SECRET|jq . < ~/.team-secrets/tokens/x.token
SECRET|curl -H "api-key: $(<~/.team-secrets/tokens/x.token)" https://x
SECRET|cat $(x-token.sh path foo)
SECRET|curl -H "api-key: $(<$(x-token.sh path foo))" https://x
# prose is not a command: quoted text with spaces does not count for MUTATE
ok|observe agent "why did the deploy fail on mysql"
ok|gh issue comment 12 -b "please deploy after the mysql fix"
ok|echo "kubectl delete pod x is the next step once approved"
ok|echo 'then rm -rf /tmp/cache and redeploy'
ok|gh pr comment 12 --body "do not git push or gh pr merge until the deploy lands"
ok|observe agent 'should we kill the stuck job or systemctl restart the host?'
ok|gh issue create -t "deploy failed" -b "psql replica lag; terraform apply pending"
ok|echo 'literal $(kubectl delete pod x) in single quotes'
# ...but strings run by a shell, a remote shell or a command substitution are commands
MUTATE|bash -c "kubectl delete pod x"
MUTATE|kubectl --context prod-east -n shop exec app-0 -- sh -c 'rm -rf /tmp/x'
MUTATE|ssh host "sudo systemctl restart x"
MUTATE|gh issue comment 12 -b "status: $(kubectl delete pod x)"
MUTATE|echo "done: `git push origin main`"
# environment dumps at any command position: after --, find -exec, wrappers, sh -c, eval, a remote shell
SECRET|kubectl --context prod-east -n shop exec app-0 -- env
SECRET|kubectl exec app-0 -- printenv
SECRET|kubectl exec -it app-0 -- /usr/bin/env
SECRET|sudo env
SECRET|sudo -u root printenv TOKEN
SECRET|exec env
SECRET|nohup env
SECRET|echo x | xargs env
SECRET|command env
SECRET|time env
SECRET|nice -n 5 printenv
SECRET|env -i env
SECRET|bash -c 'env'
SECRET|sh -c "printenv"
SECRET|bash -lc 'env | grep TOKEN'
SECRET|eval env
SECRET|ssh host env
SECRET|env>/tmp/e
SECRET|{ env; }
SECRET|find /proc -maxdepth 0 -exec env \;
SECRET|declare
SECRET|typeset
SECRET|typeset -p
SECRET|bash -c 'declare'
SECRET|set
ok|python3 -m venv env
ok|conda env list
ok|grep -r printenv .
ok|cat /etc/environment
ok|echo env
# CLI commands that print secrets or tokens
SECRET|kubectl get secret x -o yaml
SECRET|kubectl get secrets -A -o json
SECRET|kubectl get secret x -ojsonpath='{.data.password}'
SECRET|kubectl get secret/x --output=yaml
SECRET|kubectl -n ns get secret x -o yaml
SECRET|kubectl --context prod-east -n shop get secret x -o yaml
SECRET|kubectl get -o yaml secret x
SECRET|kubectl get configmaps,secrets -o yaml
SECRET|kubectl get secret x --template '{{.data.password}}'
SECRET|kubectl get --raw /api/v1/namespaces/ns/secrets/x
SECRET|kubectl config view --raw
SECRET|kubectl config view --flatten
SECRET|az account get-access-token
SECRET|gh auth token
SECRET|gh auth status --show-token
SECRET|gcloud auth print-access-token
SECRET|gcloud auth application-default print-access-token
ok|kubectl get secrets -n ns
ok|kubectl get secrets -A
ok|kubectl get secrets -o wide
ok|kubectl get secret -o name
ok|kubectl describe secret x
ok|kubectl get pods -l app=secret -o yaml
ok|kubectl config view
ok|gh auth status
# helper `path` output is only for `--file <path>`; any other consumer reads the secret
SECRET|x-token.sh path foo | xargs cat
SECRET|x-token.sh path foo |& cat
SECRET|f=$(x-token.sh path foo); cat "$f"
SECRET|x-token.sh path foo > /tmp/p
SECRET|x-token.sh path foo 2>/dev/null > /tmp/p
SECRET|ls -l $(x-token.sh path foo)
SECRET|read f < <(x-token.sh path foo)
SECRET|az keyvault secret set --vault-name v --name foo --file "$(x-token.sh path foo | xargs cat)"
SECRET|az keyvault secret set --vault-name v --name foo --file "$(x-token.sh path foo)"; cat $(x-token.sh path foo)
MUTATE|az keyvault secret set --vault-name v --name foo --file=$(x-token.sh path foo)
MUTATE|az keyvault secret set --vault-name v --name foo --file "$("$HOME/.team/bin/x-token.sh" path foo)"
ok|x-token.sh path foo 2>/dev/null
ok|x-token.sh path foo && x-token.sh check foo
ok|x-token.sh path foo || echo missing
# HTTP writes in any case or flag form
MUTATE|az rest --method DELETE --url https://management.azure.com/x
MUTATE|az rest --url x --method Patch
MUTATE|az rest -m post --url x
MUTATE|az rest --method=delete --url x
MUTATE|az rest --method "POST" --url x
MUTATE|curl --request DELETE https://x
MUTATE|curl --request=put https://x
MUTATE|curl -XPOST https://x
MUTATE|curl -X post https://x
MUTATE|curl -sX DELETE https://x
MUTATE|curl -d @/tmp/body.json https://x
MUTATE|curl --data-raw '{"a":1}' https://x
MUTATE|curl -F file=@/tmp/x https://x
MUTATE|gh api -X DELETE repos/o/r/git/refs/heads/x
MUTATE|gh api repos/o/r/issues -f title=x
ok|az rest --method get --url x
ok|az rest -m GET --url x
ok|curl -s https://x/health
ok|curl -sSfL -o /tmp/x https://x
ok|curl -X GET https://x
ok|curl -D - https://x
ok|gh api repos/o/r/pulls
# escaped or path-qualified binaries
MUTATE|/usr/local/bin/kubectl delete pod x
MUTATE|/usr/local/bin/kubectl -n ns delete pod x
MUTATE|/bin/rm -rf /data
MUTATE|\rm -rf /data
MUTATE|sudo /bin/rm -rf /data
MUTATE|ls; /bin/rm x
MUTATE|find . -name '*.tmp' -exec /bin/rm {} \;
MUTATE|/opt/mysql/bin/mysqladmin shutdown
MUTATE|./bin/deploy --env prod
MUTATE|~/bin/kubectl delete pod x
MUTATE|/usr/bin/git push origin main
ok|ls /opt/mysql
ok|cat /opt/mysql/bin/x
ok|/opt/mysql/bin/x --version
ok|cat mysql.log
ok|tail -n 50 /var/log/mysql/error.log
ok|/usr/local/bin/kubectl get pods
ok|/usr/local/bin/kubectl -n ns get deploy
# git global options before the verb are skipped to find it; an unknown one is MUTATE
MUTATE|git -C repo push origin main
MUTATE|git -c k=v push
MUTATE|git --git-dir=x push
MUTATE|git --git-dir x --work-tree y push origin HEAD
MUTATE|git --no-pager -C repo push
MUTATE|git --weird push
ok|git -C repo log --oneline -5
ok|git -c color.ui=never status
ok|git --no-pager diff
ok|git --version
CASES
[[ -f "$D/gate-cases.local" ]] && add_cases gate-cases.local <"$D/gate-cases.local"

n=${#cases[@]} fail=0 rc=0 got_lines=()
out=$(printf '%s\n' "${cases[@]}" | "$SH" "$D/opsterm.sh" classify --batch) || rc=$?
while IFS= read -r line; do got_lines[${#got_lines[@]}]="$line"; done <<<"$out"
for ((i = 0; i < n; i++)); do
  want="${cases[i]%%|*}" cmd="${cases[i]#*|}" line="${got_lines[i]-}"
  got="${line%%|*}"
  [[ "${line#*|*|}" == "$cmd" ]] || got="error (classify --batch exit $rc)"
  case "$want" in
    SECRET|MUTATE|ok) ;;
    *) echo "FAIL (${srcs[i]}) bad WANT '$want' (use SECRET, MUTATE or ok): $cmd"; fail=$((fail+1)); continue ;;
  esac
  [[ "$got" == "$want" ]] || { echo "FAIL (${srcs[i]}) want=$want got=$got: $cmd"; fail=$((fail+1)); }
done
(( rc == 0 )) || echo "FAIL: opsterm.sh classify --batch exited $rc"
echo "$((n-fail))/$n gate cases pass"; exit $((fail > 0 || rc != 0))
