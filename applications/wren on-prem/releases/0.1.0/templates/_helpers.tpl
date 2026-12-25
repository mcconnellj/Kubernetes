{{/* Common labels for the Wren application. */}}
{{- define "wren.labels" -}}
app.kubernetes.io/name: wren
app.kubernetes.io/part-of: wren
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* Selector labels must stay stable across upgrades. */}}
{{- define "wren.selectorLabels" -}}
app.kubernetes.io/name: wren
{{- end -}}
