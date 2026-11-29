{{- define "entelia.fullname" -}}
{{- printf "%s-entelia" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "entelia.labels" -}}
app.kubernetes.io/name: entelia
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}

{{- define "entelia.tokenSecret" -}}
{{- if .Values.token.existingSecret -}}{{ .Values.token.existingSecret }}{{- else -}}{{ include "entelia.fullname" . }}-token{{- end -}}
{{- end -}}

{{- define "entelia.engineImage" -}}
{{ .Values.engine.image.repository }}:{{ .Values.engine.image.tag | default .Chart.AppVersion }}
{{- end -}}

{{- define "entelia.engineUrl" -}}
http://{{ include "entelia.fullname" . }}-engine:{{ .Values.engine.service.port }}
{{- end -}}

{{- define "entelia.s3Endpoint" -}}
{{- if .Values.s3.bundled -}}http://{{ include "entelia.fullname" . }}-seaweedfs:8333{{- else -}}{{ .Values.s3.endpoint }}{{- end -}}
{{- end -}}

{{- define "entelia.s3Secret" -}}
{{- if .Values.s3.existingSecret -}}{{ .Values.s3.existingSecret }}{{- else -}}{{ include "entelia.fullname" . }}-s3{{- end -}}
{{- end -}}

{{- define "entelia.pgSecret" -}}
{{- if .Values.postgres.existingSecret -}}{{ .Values.postgres.existingSecret }}{{- else -}}{{ include "entelia.fullname" . }}-postgres{{- end -}}
{{- end -}}
