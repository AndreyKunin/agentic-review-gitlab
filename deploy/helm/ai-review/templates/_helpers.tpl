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
{{- if and (not .Values.existingSecret) (not .Values.secretFiles.enabled) -}}
{{- fail "the service needs its secrets: set existingSecret, or secretFiles.enabled with secretFiles.secretName" -}}
{{- end -}}
{{- if and .Values.secretFiles.enabled (not .Values.secretFiles.secretName) -}}
{{- fail "secretFiles.secretName is required when secretFiles.enabled" -}}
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
