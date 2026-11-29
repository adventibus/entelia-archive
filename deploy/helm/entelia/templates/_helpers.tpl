{{- define "entelia.name" -}}{{ .Release.Name }}-entelia{{- end -}}
{{- define "entelia.labels" -}}
app.kubernetes.io/name: entelia
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}
{{- define "entelia.selector" -}}
app.kubernetes.io/name: entelia
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
{{- define "entelia.tokenSecret" -}}{{ .Values.token.existingSecret | default (printf "%s-token" (include "entelia.name" .)) }}{{- end -}}
{{- define "entelia.s3Secret" -}}{{ .Values.s3.existingSecret | default (printf "%s-s3" (include "entelia.name" .)) }}{{- end -}}
{{- define "entelia.pgSecret" -}}{{ .Values.postgres.existingSecret | default (printf "%s-postgres" (include "entelia.name" .)) }}{{- end -}}
{{- define "entelia.s3Endpoint" -}}
{{- if .Values.s3.bundled -}}http://{{ include "entelia.name" . }}-seaweedfs:8333{{- else -}}{{ .Values.s3.endpoint }}{{- end -}}
{{- end -}}

{{/* The environment and volumes every entelia pod shares. */}}
{{- define "entelia.env" -}}
- name: ENTELIA_TOKEN
  valueFrom: {secretKeyRef: {name: {{ include "entelia.tokenSecret" . }}, key: token}}
- name: ENTELIA_PG_DSN
  valueFrom: {secretKeyRef: {name: {{ include "entelia.pgSecret" . }}, key: dsn}}
- name: AWS_ACCESS_KEY_ID
  valueFrom: {secretKeyRef: {name: {{ include "entelia.s3Secret" . }}, key: AWS_ACCESS_KEY_ID}}
- name: AWS_SECRET_ACCESS_KEY
  valueFrom: {secretKeyRef: {name: {{ include "entelia.s3Secret" . }}, key: AWS_SECRET_ACCESS_KEY}}
- name: AWS_REGION
  value: {{ .Values.s3.region | quote }}
- name: S3_ENDPOINT
  value: {{ include "entelia.s3Endpoint" . | quote }}
- name: S3_BUCKET
  value: {{ .Values.s3.bucket | quote }}
- name: ENTELIA_CONFIG
  value: /etc/entelia/entelia.yaml
{{- end -}}

{{/* Waits for the store and makes the bucket before an entelia process starts. */}}
{{- define "entelia.prepare" -}}
- name: prepare
  image: "{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}"
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  command: ["python", "/etc/entelia/prepare.py"]
  env:
    {{- include "entelia.env" . | nindent 4 }}
    - name: CREATE_BUCKET
      value: {{ .Values.s3.createBucket | quote }}
  volumeMounts:
    - {name: config, mountPath: /etc/entelia}
{{- end -}}

{{- define "entelia.pod" -}}
{{- $root := index . 0 -}}{{- $role := index . 1 -}}{{- $args := index . 2 -}}{{- $res := index . 3 -}}
{{- $image := printf "%s:%s" $root.Values.image.repository ($root.Values.image.tag | default $root.Chart.AppVersion) -}}
{{- if gt (len .) 4 }}{{ $image = index . 4 }}{{ end -}}
metadata:
  labels:
    {{- include "entelia.selector" $root | nindent 4 }}
    app.kubernetes.io/component: {{ $role }}
    {{- with $root.Values.podLabels }}{{ toYaml . | nindent 4 }}{{ end }}
  annotations:
    checksum/config: {{ include (print $root.Template.BasePath "/configmap.yaml") $root | sha256sum }}
spec:
  securityContext: {runAsUser: 10001, runAsNonRoot: true}
  initContainers:
    {{- include "entelia.prepare" $root | nindent 4 }}
  containers:
    - name: {{ $role }}
      image: {{ $image | quote }}
      imagePullPolicy: {{ $root.Values.image.pullPolicy }}
      args: {{ toJson $args }}
      env:
        {{- include "entelia.env" $root | nindent 8 }}
      volumeMounts:
        - {name: config, mountPath: /etc/entelia}
      resources: {{ toYaml $res | nindent 8 }}
      {{- if eq $role "console" }}
      ports: [{name: http, containerPort: 8790}]
      readinessProbe: {tcpSocket: {port: 8790}, periodSeconds: 2}
      {{- else }}
      ports: [{name: http, containerPort: 8080}]
      readinessProbe: {httpGet: {path: /health, port: 8080}, periodSeconds: 2}
      livenessProbe: {httpGet: {path: /health, port: 8080}, periodSeconds: 10, failureThreshold: 6}
      {{- end }}
  volumes:
    - name: config
      configMap: {name: {{ include "entelia.name" $root }}-config}
  {{- with $root.Values.nodeSelector }}
  nodeSelector: {{ toYaml . | nindent 4 }}
  {{- end }}
  {{- with $root.Values.tolerations }}
  tolerations: {{ toYaml . | nindent 4 }}
  {{- end }}
{{- end -}}
