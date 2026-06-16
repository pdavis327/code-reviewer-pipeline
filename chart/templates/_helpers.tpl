{{- define "crp.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "crp.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s" (include "crp.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "crp.labels" -}}
app.kubernetes.io/name: {{ include "crp.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{- define "crp.secretName" -}}
{{- if .Values.secrets.secretName -}}
{{- .Values.secrets.secretName -}}
{{- else -}}
{{- printf "%s-secrets" (include "crp.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "crp.configMapName" -}}
{{- printf "%s-config" (include "crp.fullname" .) -}}
{{- end -}}
