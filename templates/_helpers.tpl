{{/* The first six helpers are the standard ones from `helm create`. */}}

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

{{/* The helpers below are specific to this chart. */}}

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
- name: TENTRIS_PASS
  valueFrom:
    secretKeyRef:
      name: {{ . }}
      key: password
{{- end }}
{{- end }}
