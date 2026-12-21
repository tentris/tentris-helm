{{- define "tentris.replicationContainer" -}}
image: {{ printf "%s:%s" .Values.replication.image.repository .Values.replication.image.tag }}
imagePullPolicy: {{ .Values.replication.image.pullPolicy }}
{{- with .Values.securityContext }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{- define "tentris.replicationAuthEnv" -}}
- name: TENTRIS_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ .Values.auth.existingSecret }}
      key: username
- name: TENTRIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.auth.existingSecret }}
      key: password
{{- end }}

{{- define "tentris.replicationSource" -}}
- name: replication-source
  {{- include "tentris.replicationContainer" . | nindent 2 }}
  restartPolicy: Always
  args: ["source"]
  env:
    {{- include "tentris.replicationAuthEnv" . | nindent 4 }}
  ports:
    - name: replication
      containerPort: 9081
  volumeMounts:
    - name: data
      mountPath: /data
      readOnly: true
{{- end }}

{{- define "tentris.replicator" -}}
- name: replicator
  {{- include "tentris.replicationContainer" . | nindent 2 }}
  restartPolicy: Always
  args: ["follow"]
  env:
    - name: REPLICATION_SOURCE
      value: {{ printf "http://%s-replication:9081" (include "tentris.fullname" .) | quote }}
    - name: POD_NAME
      valueFrom:
        fieldRef:
          fieldPath: metadata.name
    - name: REPLICATION_INTERVAL
      value: {{ .Values.replication.intervalSeconds | quote }}
    - name: MERGE_BYTES
      value: {{ int .Values.replication.mergeBytes | quote }}
    - name: MAX_AGE_SECONDS
      value: {{ sub (int .Values.replication.maxLagSeconds) 2 | quote }}
    {{- include "tentris.replicationAuthEnv" . | nindent 4 }}
  ports:
    - name: checks
      containerPort: 9091
  startupProbe:
    httpGet:
      path: /started
      port: checks
    periodSeconds: 1
    failureThreshold: 86400
  readinessProbe:
    httpGet:
      path: /ready
      port: checks
    periodSeconds: 1
    failureThreshold: 1
  volumeMounts:
    - name: data
      mountPath: /data
    - name: replication-run
      mountPath: /run/replication
{{- end }}

{{- define "tentris.proxy" -}}
- name: proxy
  {{- include "tentris.replicationContainer" . | nindent 2 }}
  args: ["proxy"]
  env:
    - name: POD_NAME
      valueFrom:
        fieldRef:
          fieldPath: metadata.name
  volumeMounts:
    - name: replication-run
      mountPath: /run/replication
      readOnly: true
{{- end }}
