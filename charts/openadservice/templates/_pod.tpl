{{/*
Renders the pod template shared by the Deployment and the Job. Expects the merged
per-instance context and keeps the indentation of `spec.template` in both resources.
*/}}
{{- define "openadservice.podTemplate" }}
{{- $values := .Values }}
{{- $name := $values.name }}
{{- $ctx := . }}
    metadata:
      labels:
        app.kubernetes.io/name: "{{ $name }}"
        {{- range $key, $value := $values.labels }}
        {{ $key }}: {{ $value | quote }}
        {{- end }}
    spec:
      {{- if $values.hostNetwork }}
      hostNetwork: true
      dnsPolicy: ClusterFirstWithHostNet
      {{- end }}
      {{- with $values.imagePullSecrets }}
      imagePullSecrets:
      {{- range . }}
      - name: "{{ . }}"
      {{- end }}
      {{- end }}
      terminationGracePeriodSeconds: 1
      {{- if $values.gpu }}
      runtimeClassName: nvidia
      {{- end }}
      {{- with $values.nodeSelector }}
      nodeSelector:
      {{- toYaml . | nindent 8 }}
      {{- end }}
      {{- if or $values.dependsOn $values.initContainers }}
      initContainers:
      {{- range $dependency := $values.dependsOn }}
      {{- $dependencyNamePrefix := ternary $values.namePrefix "" $values.dependsOnApplyNamePrefix }}
      {{- $dependencyHost := include "openadservice.prefixedHost" (dict "host" $dependency.host "namePrefix" $dependencyNamePrefix) }}
      - name: "{{ include "openadservice.rfc1123CompliantName" (printf "%s-wait-for-%s-%v" $name $dependencyHost $dependency.port) }}"
        image: busybox:1.36
        command:
          - sh
          - -ec
          - >
            until nc -z -w 1 {{ $dependencyHost }} {{ $dependency.port }};
            do echo "waiting for '{{ $dependencyHost }}:{{ $dependency.port }}'"; sleep 1; done
      {{- end }}
      {{- with $values.initContainers }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
      {{- end }}
      containers:
      - name: "{{ $name }}"
        image: "{{ $values.image }}"
        imagePullPolicy: "{{ $values.imagePullPolicy }}"
        {{- with $values.ports }}
        ports:
        {{- range . }}
        - containerPort: {{ .targetPort }}
          {{- if .hostPort }}
          hostPort: {{ .hostPort }}
          {{- end }}
          protocol: "{{ .protocol | default "TCP" }}"
        {{- end }}
        {{- end }}
        {{- with $values.command }}
        command:
        {{- toYaml . | nindent 8 }}
        {{- end }}
        {{- with $values.args }}
        args:
        {{- toYaml . | nindent 8 }}
        {{- end }}
        {{- if $values.shm }}
        securityContext:
          capabilities:
            add:
            - IPC_LOCK
        {{- end }}
        {{- $zenohConfigOverrides := list }}
        {{- range $key, $value := $values.rmw.zenoh.configOverrides }}
        {{- $zenohConfigOverrides = append $zenohConfigOverrides (printf "%s=%s" $key (toJson $value)) }}
        {{- end }}
        {{- with (get $values.env "ZENOH_CONFIG_OVERRIDE") }}
        {{- $zenohConfigOverrides = append $zenohConfigOverrides . }}
        {{- end }}
        env:
        {{- if $values.gpu }}
        - name: NVIDIA_VISIBLE_DEVICES
          value: "all"
        - name: NVIDIA_DRIVER_CAPABILITIES
          value: "all"
        - name: __NV_PRIME_RENDER_OFFLOAD
          value: "1"
        - name: __GLX_VENDOR_LIBRARY_NAME
          value: "nvidia"
        {{- end }}
        {{- if $values.x11Display }}
        - name: DISPLAY
          value: "{{ $values.x11Display }}"
        - name: XAUTHORITY
          value: /.Xauthority
        {{- end }}
        {{- if $zenohConfigOverrides }}
        - name: ZENOH_CONFIG_OVERRIDE
          value: {{ join ";" $zenohConfigOverrides | quote }}
        {{- end }}
        {{- range $key, $value := $values.env }}
        {{- if ne $key "ZENOH_CONFIG_OVERRIDE" }}
        - name: {{ $key }}
          value: {{ $value | quote }}
        {{- end }}
        {{- end }}
        volumeMounts:
        - name: timezone
          mountPath: /etc/timezone
        - name: localtime
          mountPath: /etc/localtime
        {{- if $values.shm }}
        - name: shared-memory
          mountPath: /dev/shm
        {{- end }}
        {{- if $values.x11XauthorityFile }}
        - name: x11-unix
          mountPath: /tmp/.X11-unix
        - name: xauthority
          mountPath: /.Xauthority
        {{- end }}
        - name: "{{ include "openadservice.rfc1123CompliantName" ("DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5") }}"
          mountPath: /opt/ros/jazzy/share/rmw_zenoh_cpp/config/DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5
          subPath: DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5
        {{- if and $values.rosParamFileMountPath $values.rosParamFileData }}
        - name: "{{ include "openadservice.rfc1123CompliantName" ($values.rosParamFileMountPath | base) }}"
          mountPath: "{{ $values.rosParamFileMountPath }}"
          subPath: "{{ $values.rosParamFileMountPath | base }}"
        {{- end }}
        {{- range $values.volumes }}
        {{- if or (and .data (not (empty (tpl .data $ctx)))) .hostPath .configMapName .image .persistentVolumeClaim }}
        - name: "{{ include "openadservice.volumeName" .mountPath }}"
          mountPath: "{{ .mountPath }}"
        {{- if or .data .configMapName }}
          subPath: "{{ .configMapKey | default (.mountPath | base) }}"
        {{- else if .image }}
        {{- with .imagePath }}
          subPath: "{{ . }}"
        {{- end }}
        {{- else if .persistentVolumeClaim }}
        {{- with .persistentVolumeClaimPath }}
          subPath: "{{ . }}"
        {{- end }}
        {{- end }}
        {{- if or .image .readOnly }}
          readOnly: true
        {{- end }}
        {{- end }}
        {{- end }}
      volumes:
      - name: timezone
        hostPath:
          path: /etc/timezone
      - name: localtime
        hostPath:
          path: /etc/localtime
      {{- if $values.shm }}
      - name: shared-memory
        hostPath:
          path: /dev/shm
          type: Directory
      {{- end }}
      {{- if $values.x11XauthorityFile }}
      - name: x11-unix
        hostPath:
          path: /tmp/.X11-unix
      - name: xauthority
        hostPath:
          path: "{{ $values.x11XauthorityFile }}"
      {{- end }}
      - name: "{{ include "openadservice.rfc1123CompliantName" ("DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5") }}"
        configMap:
          name: "{{ include "openadservice.rfc1123CompliantName" (printf "%s-%s" $name ("DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5")) }}"
      {{- if and $values.rosParamFileMountPath $values.rosParamFileData }}
      - name: "{{ include "openadservice.rfc1123CompliantName" ($values.rosParamFileMountPath | base) }}"
        configMap:
          name: "{{ include "openadservice.rfc1123CompliantName" (printf "%s-%s" $name ($values.rosParamFileMountPath | base)) }}"
      {{- end }}
      {{- range $values.volumes }}
      {{- if or (and .data (not (empty (tpl .data $ctx)))) .hostPath .configMapName .image .persistentVolumeClaim }}
      - name: "{{ include "openadservice.volumeName" .mountPath }}"
      {{- if .data }}
        configMap:
          name: "{{ include "openadservice.inlineConfigMapName" (dict "root" $ctx "mountPath" .mountPath) }}"
      {{- else if .configMapName }}
        configMap:
          name: "{{ tpl .configMapName $ctx }}"
      {{- else if .hostPath }}
        hostPath:
          path: "{{ tpl .hostPath $ctx }}"
      {{- else if .image }}
        image:
          reference: "{{ tpl .image $ctx }}"
          pullPolicy: "{{ $values.imagePullPolicy }}"
      {{- else if .persistentVolumeClaim }}
        persistentVolumeClaim:
          claimName: "{{ tpl .persistentVolumeClaim $ctx }}"
      {{- end }}
      {{- end }}
      {{- end }}
{{- end }}
