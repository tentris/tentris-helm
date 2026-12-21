{{- define "tentris.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "tentris.fullname" -}}
{{- $fullname := "" }}
{{- if .Values.fullnameOverride }}
{{- $fullname = .Values.fullnameOverride | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- $fullname = .Release.Name | trimSuffix "-" }}
{{- else }}
{{- $fullname = printf "%s-%s" .Release.Name $name | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- if gt (len $fullname) 52 }}
{{- fail (printf "The name %q has %d characters, but a StatefulSet name can have at most 52. Use a shorter release name or fullnameOverride." $fullname (len $fullname)) }}
{{- end }}
{{- $fullname }}
{{- end }}

{{- define "tentris.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "tentris.selectorLabels" -}}
app.kubernetes.io/name: {{ include "tentris.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "tentris.labels" -}}
helm.sh/chart: {{ include "tentris.chart" . }}
{{ include "tentris.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "tentris.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "tentris.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "tentris.scheme" -}}
{{- if .Values.tls.existingSecret }}https{{ else }}http{{ end }}
{{- end }}

{{/*
An HTTP probe against one of tentris's health endpoints.
It takes a dict, because a helper receives only one argument.
ctx is the chart context, which the helper needs to read the values.
path is the health endpoint.
settings are the probe timings from the values.
*/}}
{{- define "tentris.httpProbe" -}}
httpGet:
  path: {{ .path }}
  port: {{ include "tentris.scheme" .ctx }}
  scheme: {{ include "tentris.scheme" .ctx | upper }}
{{ toYaml .settings }}
{{- end }}

{{- define "tentris.authEnv" -}}
{{- with .Values.auth.existingSecret }}
- name: TENTRIS_USER
  valueFrom:
    secretKeyRef:
      name: {{ . }}
      key: username
- name: TENTRIS_PASS_FILE
  value: /auth/password
{{- end }}
{{- end }}

{{/*
The replicas run in their own StatefulSet, named after the release with the suffix -ro.
Their name label differs from the primary's, so the primary's StatefulSet and Service never select them.
*/}}
{{- define "tentris.replicaName" -}}
{{- $name := printf "%s-ro" (include "tentris.fullname" .) }}
{{- if gt (len $name) 52 }}
{{- fail (printf "The name %q has %d characters, but a StatefulSet name can have at most 52. Use a shorter release name or fullnameOverride." $name (len $name)) }}
{{- end }}
{{- $name }}
{{- end }}

{{- define "tentris.replicaSelectorLabels" -}}
app.kubernetes.io/name: {{ include "tentris.name" . }}-replica
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "tentris.replicaLabels" -}}
helm.sh/chart: {{ include "tentris.chart" . }}
{{ include "tentris.replicaSelectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "tentris.replicationImage" -}}
{{- printf "%s:%s" .Values.replication.image.repository .Values.replication.image.tag }}
{{- end }}

{{- define "tentris.image" -}}
{{- printf "%s:%s" .Values.image.repository (default (printf "v%s" .Chart.AppVersion) .Values.image.tag) }}
{{- end }}

{{/*
The config file of a role.
With replication, the primary never clears its transaction log, because the replicas read it.
So the chart sets serve.limit-snapshots to 0 in the primary's config.
A replica applies a minute of the primary's inserts as one update, so its request body limit is raised.
*/}}
{{- define "tentris.config" -}}
{{- $config := .ctx.Values.config | default "" }}
{{- if .ctx.Values.replication.enabled }}
{{- $parsed := fromToml $config }}
{{- if hasKey $parsed "Error" }}
{{- fail (printf "config is not valid TOML: %s" (get $parsed "Error")) }}
{{- end }}
{{- $serve := get $parsed "serve" | default dict }}
{{- if eq .role "primary" }}
{{- $_ := set $serve "limit-snapshots" 0 }}
{{- else }}
{{- $_ := set $serve "limit-query-and-update-request-body-size" (int .ctx.Values.replication.requestBodyBytes) }}
{{- $_ := set $serve "auto-repair" true }}
{{- end }}
{{- $_ := set $parsed "serve" $serve }}
{{- toToml $parsed }}
{{- else }}
{{- $config }}
{{- end }}
{{- end }}
