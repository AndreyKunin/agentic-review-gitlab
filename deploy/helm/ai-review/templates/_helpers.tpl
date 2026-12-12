{{- define "ai-review.name" -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "ai-review.labels" -}}
app.kubernetes.io/name: ai-review
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "ai-review.selector" -}}
app.kubernetes.io/name: ai-review
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "ai-review.serviceAccount" -}}
{{- default (include "ai-review.name" .) .Values.serviceAccount.name -}}
{{- end -}}

{{- define "ai-review.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}
{{- end -}}
{{- end -}}

{{- define "ai-review.check" -}}
{{- if not .Values.gitlabUrl -}}
{{- fail "gitlabUrl is required (https://gitlab.example.com)" -}}
{{- end -}}
{{- if not .Values.seedDefaults -}}
{{- fail "seedDefaults is required: the service's settings file, which chooses the model (write it with ai-review config init; there is no default model)" -}}
{{- end -}}
{{- if and .Values.secretFiles.enabled (not .Values.secretFiles.secretName) -}}
{{- fail "secretFiles.secretName is required when secretFiles.enabled" -}}
{{- end -}}
{{- /* where the secrets come from follows secrets.provider of the settings file */ -}}
{{- $secrets := include "ai-review.secrets" . | fromYaml -}}
{{- $provider := $secrets.provider | default "environment" -}}
{{- if eq $provider "environment" -}}
{{- if not .Values.existingSecret -}}
{{- fail "secrets.provider environment: set existingSecret, a Secret whose keys become the service's environment variables" -}}
{{- end -}}
{{- else if eq $provider "kubernetes" -}}
{{- if not (and .Values.secretFiles.enabled .Values.secretFiles.secretName) -}}
{{- fail "secrets.provider kubernetes: set secretFiles.enabled and secretFiles.secretName, a Secret mounted as files" -}}
{{- end -}}
{{- $directory := ($secrets.kubernetes | default dict).directory -}}
{{- if and $directory (ne $directory .Values.secretFiles.mountPath) -}}
{{- fail (printf "secretFiles.mountPath (%s) must be secrets.kubernetes.directory (%s) of the settings file" .Values.secretFiles.mountPath $directory) -}}
{{- end -}}
{{- else if eq $provider "vault" -}}
{{- if not (include "ai-review.vaultTokenFile" .) -}}
{{- fail "secrets.vault.token_file is required: the chart mounts the service account's token for Vault there" -}}
{{- end -}}
{{- end -}}
{{- if and .Values.ingress.enabled (not .Values.ingress.host) -}}
{{- fail "ingress.host is required when the ingress is enabled" -}}
{{- end -}}
{{- if .Values.networkPolicy.enabled -}}
{{- $e := .Values.networkPolicy.egress -}}
{{- if not (or $e.gitlab.cidrs $e.proxy.cidrs $e.extra) -}}
{{- fail "networkPolicy.egress: give the CIDRs of GitLab (egress.gitlab.cidrs) or of an egress proxy (egress.proxy.cidrs) — with none, the service could reach nothing; or set networkPolicy.enabled: false if the platform enforces egress itself" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- /* the settings file's secrets section, as YAML ({} without one) */ -}}
{{- define "ai-review.secrets" -}}
{{- $seed := fromYaml (.Values.seedDefaults | default "") -}}
{{- toYaml ($seed.secrets | default dict) -}}
{{- end -}}

{{- /* Vault: where the service reads its service account's token (secrets.vault.token_file); "" otherwise */ -}}
{{- define "ai-review.vaultTokenFile" -}}
{{- $secrets := include "ai-review.secrets" . | fromYaml -}}
{{- if eq ($secrets.provider | default "") "vault" -}}
{{- ($secrets.vault | default dict).token_file | default "" -}}
{{- end -}}
{{- end -}}
