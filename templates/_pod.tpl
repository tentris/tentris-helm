{{/*
The pod template of the primary (role "primary") and of the replicas (role "replica").
It takes a dict, because a helper receives only one argument: ctx is the chart context.

The primary serves reads and writes on port 9080. With replication, its sidecar replication-source
serves the transaction log on port 9081 and writes a clock into the data every second.

A replica's Tentris listens only on 127.0.0.1:9090. Its sidecar replicator copies the primary's data
before Tentris starts, then applies every write of the primary in order. The container proxy serves
port 9080: it passes reads, refuses writes, and names the replica and its lag in response headers.
*/}}
{{- define "tentris.podTemplate" -}}
{{- $c := .ctx }}
{{- $replica := eq .role "replica" }}
{{- $replication := $c.Values.replication.enabled }}
{{- $port := 9080 }}
{{- $internalPort := 9090 }}
{{- $replicationPort := 9081 }}
{{- $initContainers := $c.Values.initContainers | default list -}}
metadata:
  annotations:
    # Restarts the pod when the config changes.
    checksum/config: {{ include "tentris.config" (dict "ctx" $c "role" .role) | sha256sum }}
    {{- if $replication }}
    {{- if $replica }}
    checksum/replication: {{ printf "%s%s" ($c.Files.Get "files/replication/replica.py") ($c.Files.Get "files/replication/proxy.py") | sha256sum }}
    {{- else }}
    checksum/replication: {{ $c.Files.Get "files/replication/source.py" | sha256sum }}
    {{- end }}
    {{- end }}
    {{- with $c.Values.podAnnotations }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
  labels:
    {{- if $replica }}
    {{- include "tentris.replicaSelectorLabels" $c | nindent 4 }}
    {{- else }}
    {{- include "tentris.selectorLabels" $c | nindent 4 }}
    {{- end }}
    {{- with $c.Values.podLabels }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
spec:
  serviceAccountName: {{ include "tentris.serviceAccountName" $c }}
  # tentris does not talk to the Kubernetes API.
  automountServiceAccountToken: false
  # tentris does not use any of the env vars introduced by `enableServiceLinks`.
  # Note: If enabled, the introduced env vars are prefixed with their corresponding service's name (tentris -> TENTRIS_).
  #       If we end up enabling it, we need to ensure that they do not clash with the container's env vars.
  enableServiceLinks: false
  terminationGracePeriodSeconds: {{ $c.Values.terminationGracePeriodSeconds }}
  {{- with $c.Values.imagePullSecrets }}
  imagePullSecrets:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with $c.Values.podSecurityContext }}
  securityContext:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- if or $replication $initContainers }}
  initContainers:
    {{- if and $replication (not $replica) }}
    # A sidecar: Kubernetes starts it before tentris and stops it after tentris.
    - name: replication-source
      image: {{ include "tentris.image" $c }}
      imagePullPolicy: {{ $c.Values.image.pullPolicy }}
      restartPolicy: Always
      command: ["python3", "-u", "/replication/source.py"]
      env:
        - name: REPLICATION_PORT
          value: {{ $replicationPort | quote }}
        - name: TENTRIS_LOCAL
          value: {{ printf "http://127.0.0.1:%d" $port | quote }}
        {{- include "tentris.replicationAuthEnv" $c | nindent 8 }}
      ports:
        - name: replication
          containerPort: {{ $replicationPort }}
          protocol: TCP
      {{- with $c.Values.securityContext }}
      securityContext:
        {{- toYaml . | nindent 8 }}
      {{- end }}
      volumeMounts:
        - name: data
          mountPath: /data
          readOnly: true
        - name: replication
          mountPath: /replication
          readOnly: true
    {{- end }}
    {{- if $replica }}
    # A sidecar that copies the primary's data before tentris starts (its startup probe holds tentris back),
    # and then applies the primary's writes once per intervalSeconds. It is ready while the data is at most
    # maxLagSeconds old.
    - name: replicator
      image: {{ include "tentris.image" $c }}
      imagePullPolicy: {{ $c.Values.image.pullPolicy }}
      restartPolicy: Always
      command: ["python3", "-u", "/replication/replica.py"]
      env:
        - name: REPLICATION_SOURCE
          value: {{ printf "http://%s-replication.%s.svc:%d" (include "tentris.fullname" $c) $c.Release.Namespace $replicationPort | quote }}
        - name: TENTRIS_LOCAL
          value: {{ printf "http://127.0.0.1:%d" $internalPort | quote }}
        - name: POD_NAME
          valueFrom:
            fieldRef:
              fieldPath: metadata.name
        - name: READY_PORT
          value: "9091"
        - name: REPLICATION_INTERVAL
          value: {{ $c.Values.replication.intervalSeconds | quote }}
        - name: MERGE_BYTES
          value: {{ div (int $c.Values.replication.requestBodyBytes) 2 | quote }}
        # The probe runs every second and the Service needs about a second to follow,
        # so the replica leaves the Service 2 seconds before its data reaches maxLagSeconds.
        - name: MAX_AGE_SECONDS
          value: {{ sub (int $c.Values.replication.maxLagSeconds) 2 | quote }}
        {{- include "tentris.replicationAuthEnv" $c | nindent 8 }}
      ports:
        - name: checks
          containerPort: 9091
          protocol: TCP
      # HTTP probes run in the kubelet. An exec probe would start processes in the container every second.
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
        timeoutSeconds: 1
        failureThreshold: 1
      {{- with $c.Values.securityContext }}
      securityContext:
        {{- toYaml . | nindent 8 }}
      {{- end }}
      volumeMounts:
        - name: data
          mountPath: /data
        - name: replication
          mountPath: /replication
          readOnly: true
        - name: replication-run
          mountPath: /run/replication
    {{- end }}
    {{- with $initContainers }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
  {{- end }}
  containers:
    - name: tentris
      image: {{ include "tentris.image" $c }}
      imagePullPolicy: {{ $c.Values.image.pullPolicy }}
      # The bind address is passed as an argument as it has higher prio than all other options.
      {{- if $replica }}
      # A replica's tentris is reachable only through the proxy and the replicator in its pod.
      args: [{{ printf "127.0.0.1:%d" $internalPort | quote }}]
      {{- else }}
      args: [{{ printf "[::]:%d" $port | quote }}]
      {{- end }}
      env:
        # tentris only opens a datastore folder that it owns.
        # Without root it cannot own the top folder (/data) of the volume.
        # It creates this folder below it instead (/data/db).
        - name: TENTRIS_DATASTORE_PATH
          value: /data/db
        # To avoid crash loops
        - name: TENTRIS_DISCARD_INCOMPLETE_INIT
          value: "true"
        {{- include "tentris.authEnv" $c | nindent 8 }}
        {{- if $c.Values.tls.existingSecret }}
        - name: TENTRIS_TLS_CERT
          value: /tls/tls.crt
        - name: TENTRIS_TLS_KEY
          value: /tls/tls.key
        {{- end }}
        {{- with $c.Values.extraEnv }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
      ports:
        # Named after the scheme, http or https.
        # The probes and the Service refer to the port by this name.
        # On a replica, the proxy listens on this port.
        - name: {{ include "tentris.scheme" $c }}
          containerPort: {{ $port }}
          protocol: TCP
      startupProbe:
        {{- include "tentris.httpProbe" (dict "ctx" $c "path" "/health/live" "settings" $c.Values.startupProbe) | nindent 8 }}
      livenessProbe:
        {{- include "tentris.httpProbe" (dict "ctx" $c "path" "/health/live" "settings" $c.Values.livenessProbe) | nindent 8 }}
      readinessProbe:
        {{- include "tentris.httpProbe" (dict "ctx" $c "path" "/health/ready" "settings" $c.Values.readinessProbe) | nindent 8 }}
      {{- with $c.Values.resources }}
      resources:
        {{- toYaml . | nindent 8 }}
      {{- end }}
      {{- with $c.Values.securityContext }}
      securityContext:
        {{- toYaml . | nindent 8 }}
      {{- end }}
      volumeMounts:
        - name: data
          mountPath: /data
        - name: config
          mountPath: /config
          readOnly: true
        - name: logs
          mountPath: /logs
        # The entrypoint writes the merged config here, and the root filesystem is read-only.
        - name: tmp
          mountPath: /tmp
        {{- if $c.Values.auth.existingSecret }}
        - name: auth
          mountPath: /auth
          readOnly: true
        {{- end }}
        {{- if $c.Values.tls.existingSecret }}
        - name: tls
          mountPath: /tls
          readOnly: true
        {{- end }}
        {{- with $c.Values.extraVolumeMounts }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
    {{- if $replica }}
    - name: proxy
      image: {{ include "tentris.image" $c }}
      imagePullPolicy: {{ $c.Values.image.pullPolicy }}
      command: ["python3", "-u", "/replication/proxy.py"]
      env:
        - name: PROXY_PORT
          value: {{ $port | quote }}
        - name: TENTRIS_LOCAL
          value: {{ printf "http://127.0.0.1:%d" $internalPort | quote }}
        - name: POD_NAME
          valueFrom:
            fieldRef:
              fieldPath: metadata.name
      {{- with $c.Values.securityContext }}
      securityContext:
        {{- toYaml . | nindent 8 }}
      {{- end }}
      volumeMounts:
        - name: replication
          mountPath: /replication
          readOnly: true
        - name: replication-run
          mountPath: /run/replication
          readOnly: true
    {{- end }}
  volumes:
    # The image expects the config and the license in the same directory.
    - name: config
      projected:
        sources:
          - configMap:
              name: {{ if $replica }}{{ include "tentris.replicaName" $c }}{{ else }}{{ include "tentris.fullname" $c }}{{ end }}
          {{- if $c.Values.license.existingSecret }}
          - secret:
              name: {{ $c.Values.license.existingSecret }}
              # Keeps the pod from starting when the Secret lacks this key, instead of running without a license.
              items:
                - key: tentris-license.toml
                  path: tentris-license.toml
                  # Tentris reads the license through its group (set by fsGroup)
                  mode: 0440
          {{- end }}
    # Tentris keeps at most two debug log files of 1GiB each.
    # Kubernetes evicts the pod if the folder grows past this limit.
    - name: logs
      emptyDir:
        sizeLimit: 5Gi
    - name: tmp
      emptyDir: {}
    {{- if $c.Values.auth.existingSecret }}
    - name: auth
      secret:
        secretName: {{ $c.Values.auth.existingSecret }}
        # Keeps the pod from starting when the Secret lacks this key, instead of creating a user with an empty password.
        items:
          - key: password
            path: password
            # Tentris reads the password through its group (set by fsGroup)
            mode: 0440
    {{- end }}
    {{- if $c.Values.tls.existingSecret }}
    - name: tls
      secret:
        secretName: {{ $c.Values.tls.existingSecret }}
        # Tentris reads the key through its group (set by fsGroup)
        defaultMode: 0440
    {{- end }}
    {{- if $replication }}
    - name: replication
      configMap:
        name: {{ include "tentris.fullname" $c }}-replication
    {{- end }}
    {{- if $replica }}
    # The replicator writes the clock of its last applied write here, and the proxy and the probe read it.
    - name: replication-run
      emptyDir:
        medium: Memory
        sizeLimit: 1Mi
    {{- end }}
    {{- if not $c.Values.persistence.enabled }}
    - name: data
      emptyDir: {}
    {{- end }}
    {{- with $c.Values.extraVolumes }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
  {{- with $c.Values.nodeSelector }}
  nodeSelector:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with $c.Values.affinity }}
  affinity:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with $c.Values.tolerations }}
  tolerations:
    {{- toYaml . | nindent 4 }}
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
