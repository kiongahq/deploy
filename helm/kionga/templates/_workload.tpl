{{- /*
The gateway Deployment and the one-off Jobs that run its image with its exact
configuration (credentialRewrap) share these. Each takes
(dict "root" $ "name" <component name> "component" <component values>).
*/ -}}
{{- define "kionga.componentEnv" -}}
{{- $root := .root }}{{- $name := .name }}{{- $component := .component -}}
- {name: KIONGA_CONFIG_FILE, value: /etc/kionga/config.json}
- {name: PORT, value: {{ $component.port | quote }}}
{{- if eq $name "gateway" }}
- {name: METRICS_PORT, value: "9090"}
{{- end }}
- {name: KIONGA_TARGET_NAMESPACE, value: {{ $root.Values.workspaceNamespace | quote }}}
- {name: KIONGA_CONTROL_NAMESPACE, value: {{ $root.Release.Namespace | quote }}}
- {name: KIONGA_AGENT_NAMESPACE, value: {{ $root.Values.workspaceNamespace | quote }}}
- {name: KIONGA_WORKSPACE_NAMESPACE, value: {{ $root.Values.workspaceNamespace | quote }}}
- {name: WORKSPACE_STORAGE_CLASS, value: {{ $root.Values.storageClass | quote }}}
- {name: KIONGA_URL, value: "http://{{ $root.Release.Name }}-gateway.{{ $root.Release.Namespace }}.svc:8080"}
{{- if has $name (list "gateway" "operator") }}
{{- include "kionga.runtimeEnv" $root | nindent 0 }}
{{- end }}
{{- if and (eq $name "gateway") $root.Values.pipelineExecutor.kubernetes }}
- {name: KIONGA_EXECUTOR, value: kubernetes}
- {name: KIONGA_K8S_NAMESPACE, value: {{ $root.Values.pipelineExecutor.namespace | quote }}}
{{- end }}
- {name: TRACE_PROXY_IMAGE, value: {{ index $root.Values.images "trace-proxy" | quote }}}
- {name: WORKBENCH_IMAGE, value: {{ $root.Values.images.jupyter | quote }}}
- {name: IDE_IMAGE, value: {{ $root.Values.images.ide | quote }}}
- {name: LANGFLOW_IMAGE, value: {{ $root.Values.images.langflow | quote }}}
- {name: LANGFLOW_SIDECAR_IMAGE, value: {{ index $root.Values.images "langflow-sidecar" | quote }}}
- {name: KIONGA_LANGFLOW_AGENT_IMAGE, value: {{ index $root.Values.images "langflow-agent-runtime" | quote }}}
{{- if eq $name "operator" }}
# Function schedule CronJobs run the operator image's invoke-function command.
- {name: KIONGA_FUNCTION_TRIGGER_IMAGE, value: {{ $root.Values.images.operator | quote }}}
{{- end }}
{{- if eq $name "gateway" }}
- {name: KIONGA_NATIVE_AGENT_IMAGE, value: {{ index $root.Values.images "agent-runtime" | quote }}}
{{- if $root.Values.agentDesigner.enabled }}
- {name: KIONGA_AGENT_DESIGNER_RUNNER_URL, value: "http://{{ $root.Release.Name }}-agent-designer-runner.{{ $root.Release.Namespace }}.svc:9100"}
- {name: KIONGA_AGENT_DESIGNER_CALLBACK_URL, value: "http://{{ $root.Release.Name }}-gateway.{{ $root.Release.Namespace }}.svc:8087/api/v1"}
- {name: KIONGA_AGENT_DESIGNER_RUNNER_TOKEN_FILE, value: /run/designer/KIONGA_DESIGNER_RUNNER_TOKEN}
{{- end }}
{{- with $root.Values.agentTeams }}
{{- if .turnTimeoutSeconds }}
- {name: KIONGA_AGENT_TURN_TIMEOUT_SECONDS, value: {{ .turnTimeoutSeconds | quote }}}
{{- end }}
{{- if .compactThresholdTokens }}
- {name: KIONGA_TEAM_COMPACT_THRESHOLD_TOKENS, value: {{ .compactThresholdTokens | quote }}}
{{- end }}
{{- if .workerPool }}
- {name: KIONGA_TEAM_WORKER_POOL, value: {{ .workerPool | quote }}}
{{- end }}
{{- if .sandboxRetentionSeconds }}
- {name: KIONGA_TEAM_SANDBOX_RETENTION_SECONDS, value: {{ .sandboxRetentionSeconds | quote }}}
{{- end }}
{{- if .scheduler }}
{{- if ne .scheduler "off" }}{{ fail "agentTeams.scheduler can only be off" }}{{ end }}
- {name: KIONGA_TEAM_SCHEDULER, value: "off"}
{{- end }}
{{- end }}
{{- with $root.Values.secretReferences }}
{{- $refs := . }}
{{- /* The gateway refuses these at resolve time; stop here rather than overwrite one. */ -}}
{{- $exempt := list "OPENFAAS_PASSWORD" "MLFLOW_TOKEN" }}
{{- $own := concat $exempt (list "DATABASE_URL" "OIDC_CLIENT_SECRET" "KIONGA_INTERNAL_TOKEN" "KIONGA_CREDENTIAL_KEY" "S3_ACCESS_KEY" "S3_SECRET_KEY" "AWS_ACCESS_KEY_ID" "AWS_SECRET_ACCESS_KEY" "REDIS_URL" "KAFKA_REST_TOKEN" "LANGFUSE_SECRET_KEY" "OPENAI_API_KEY" "ANTHROPIC_API_KEY" "LLM_UPSTREAM_API_KEY" "KIONGA_JUPYTER_TOKEN" "KIONGA_IDE_PASSWORD" "TRACE_SINK_TOKEN" "KIONGA_LOCAL_PASSWORD" "KIONGA_AGENT_DESIGNER_RUNNER_TOKEN" "KIONGA_DESIGNER_RUNNER_TOKEN" "KIONGA_SANDBOX_TOKEN" "KIONGA_KB_SECRET_REFS" "KIONGA_CONNECTION_SECRET_REFS" "KIONGA_FEATURE_SECRET_REFS" "KIONGA_STORAGE_SECRET_REFS" "KIONGA_PLATFORM_SECRET_REFS") }}
{{- $allowed := concat .knowledgeAllowlist .connectionAllowlist .featureAllowlist .storageAllowlist .platformAllowlist }}
{{- range $allowed }}
{{- if has . $own }}{{ fail (printf "secretReferences cannot name %s" .) }}{{ end }}
{{- end }}
{{- range $name, $list := dict "KIONGA_KB_SECRET_REFS" .knowledgeAllowlist "KIONGA_CONNECTION_SECRET_REFS" .connectionAllowlist "KIONGA_FEATURE_SECRET_REFS" .featureAllowlist "KIONGA_STORAGE_SECRET_REFS" .storageAllowlist "KIONGA_PLATFORM_SECRET_REFS" .platformAllowlist }}
{{- if $list }}
- {name: {{ $name }}, value: {{ join "," $list | quote }}}
{{- end }}
{{- end }}
{{- range .names }}
{{- if and (has . $own) (not (has . $exempt)) }}{{ fail (printf "secretReferences cannot name %s" .) }}{{ end }}
{{- if not (or (hasPrefix "KIONGA_KB_SECRET_" .) (hasPrefix "KIONGA_CONNECTION_SECRET_" .) (hasPrefix "KIONGA_FEATURE_SECRET_" .) (hasPrefix "KIONGA_STORAGE_SECRET_" .) (hasPrefix "KIONGA_PLATFORM_SECRET_" .) (has . $exempt) (has . (list "KIONGA_QDRANT_KEY" "KIONGA_KNOWLEDGE_DSN" "KIONGA_AGENT_API_TOKEN" "FEAST_TOKEN" "LAKE_CREDENTIALS")) (has . $allowed)) }}
{{- fail (printf "secretReferences.names: %s needs a scope prefix such as KIONGA_KB_SECRET_, or an allowlist entry" .) }}
{{- end }}
- name: {{ . }}
  valueFrom: {secretKeyRef: {name: {{ $refs.secretName }}, key: {{ . }}}}
{{- end }}
{{- end }}
{{- with $root.Values.secretStore.openbao.transit }}
{{- if .enabled }}
{{- if not (hasPrefix "https://" .address) }}{{ fail "secretStore.openbao.transit.address must be an https:// URL" }}{{ end }}
{{- if not (has "KIONGA_SIGNING_KEY" $component.secrets) }}{{ fail "secretStore.openbao.transit needs KIONGA_SIGNING_KEY in components.gateway.secrets" }}{{ end }}
# The credential key stays in OpenBao transit; the gateway logs in
# with its service-account token.
- {name: KIONGA_KEY_PROVIDER, value: openbao}
- {name: OPENBAO_ADDR, value: {{ .address | quote }}}
- {name: OPENBAO_TRANSIT_KEY, value: {{ .key | quote }}}
- {name: OPENBAO_AUTH_ROLE, value: {{ default (printf "%s-gateway" $root.Release.Name) .role | quote }}}
{{- if $root.Values.secretStore.openbao.caBundle }}
- {name: OPENBAO_CACERT_FILE, value: /etc/kionga/openbao/ca.crt}
{{- end }}
{{- end }}
{{- end }}
{{- if $root.Values.sandbox.enabled }}
- {name: KIONGA_SANDBOX_URL, value: "http://{{ $root.Release.Name }}-sandbox-manager.{{ $root.Release.Namespace }}.svc:8088"}
- name: KIONGA_SANDBOX_TOKEN
  valueFrom: {secretKeyRef: {name: {{ $root.Values.sandbox.secretName }}, key: KIONGA_SANDBOX_TOKEN}}
{{- end }}
{{- end }}
{{- if and (eq $name "operator") $root.Values.imagePullSecrets }}
{{- $pullSecrets := list }}
{{- range $root.Values.imagePullSecrets }}{{ $pullSecrets = append $pullSecrets .name }}{{ end }}
# Workspace and agent pods in workspaceNamespace reference the same
# Secret names; create the Secrets there too.
- {name: KIONGA_IMAGE_PULL_SECRETS, value: {{ join "," $pullSecrets | quote }}}
{{- end }}
{{- if $root.Values.trustedCA.configMapName }}
# Private CA for PostgreSQL, the identity provider or internal
# endpoints, added to the system roots. PostgreSQL can also name it:
# sslrootcert=/etc/kionga/ca/{{ $root.Values.trustedCA.key }}.
- {name: SSL_CERT_DIR, value: "/etc/ssl/certs:/etc/kionga/ca"}
{{- end }}
{{- range $component.secrets }}
- {name: {{ . }}_FILE, value: /run/secrets/{{ . }}}
{{- end }}
{{- with $component.extraEnv }}
{{- toYaml . | nindent 0 }}
{{- end }}
{{- end }}

{{- define "kionga.componentVolumeMounts" -}}
{{- $root := .root }}{{- $name := .name }}{{- $component := .component -}}
- {name: config, mountPath: /etc/kionga, readOnly: true}
- {name: tmp, mountPath: /tmp}
{{- if $component.secrets }}
- {name: secrets, mountPath: /run/secrets, readOnly: true}
{{- end }}
{{- if and (eq $name "gateway") $root.Values.agentDesigner.enabled }}
- {name: designer-token, mountPath: /run/designer, readOnly: true}
{{- end }}
{{- if $root.Values.trustedCA.configMapName }}
- {name: trusted-ca, mountPath: /etc/kionga/ca, readOnly: true}
{{- end }}
{{- if and (eq $name "gateway") $root.Values.secretStore.openbao.transit.enabled $root.Values.secretStore.openbao.caBundle }}
- {name: openbao-ca, mountPath: /etc/kionga/openbao, readOnly: true}
{{- end }}
{{- end }}

{{- define "kionga.componentVolumes" -}}
{{- $root := .root }}{{- $name := .name }}{{- $component := .component -}}
- name: config
  configMap: {name: {{ $root.Release.Name }}-config}
- name: tmp
  emptyDir: {sizeLimit: 128Mi}
{{- if $root.Values.trustedCA.configMapName }}
- name: trusted-ca
  configMap:
    name: {{ $root.Values.trustedCA.configMapName }}
    items: [{key: {{ $root.Values.trustedCA.key }}, path: {{ $root.Values.trustedCA.key }}}]
{{- end }}
{{- if and (eq $name "gateway") $root.Values.secretStore.openbao.transit.enabled $root.Values.secretStore.openbao.caBundle }}
- name: openbao-ca
  configMap:
    name: {{ printf "%s-openbao-ca" $root.Release.Name }}
    items: [{key: ca.crt, path: ca.crt}]
{{- end }}
{{- if and (eq $name "gateway") $root.Values.agentDesigner.enabled }}
- name: designer-token
  secret:
    secretName: {{ $root.Values.agentDesigner.secretName }}
    defaultMode: 0440
    items: [{key: KIONGA_DESIGNER_RUNNER_TOKEN, path: KIONGA_DESIGNER_RUNNER_TOKEN}]
{{- end }}
{{- if $component.secrets }}
- name: secrets
  secret:
    secretName: {{ index $root.Values.secretNames $name }}
    defaultMode: 0440
    items:
      {{- range $component.secrets }}
      - {key: {{ . }}, path: {{ . }}}
      {{- end }}
{{- end }}
{{- end }}

{{- define "kionga.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 65532
runAsGroup: 65532
fsGroup: 65532
seccompProfile: {type: RuntimeDefault}
{{- end }}

{{- define "kionga.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: {drop: [ALL]}
{{- end }}
