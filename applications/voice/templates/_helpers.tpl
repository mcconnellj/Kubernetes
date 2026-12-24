{{/* Common labels for the voice application. */}}
{{- define "voice.labels" -}}
app.kubernetes.io/name: voice
app.kubernetes.io/part-of: voice
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* Selector labels must stay stable across upgrades. */}}
{{- define "voice.selectorLabels" -}}
app.kubernetes.io/name: voice
{{- end -}}

{{/* Image reference used by both servers. */}}
{{- define "voice.image" -}}
{{- printf "%s:%s" .Values.image.repository .Values.image.tag -}}
{{- end -}}

{{/* Non-secret runtime settings shared by both servers. */}}
{{- define "voice.runtimeEnv" -}}
- name: VOICE_OLLAMA_STT_BASE_URL
  value: {{ .Values.backends.sttUrl | quote }}
- name: VOICE_OLLAMA_TTS_BASE_URL
  value: {{ .Values.backends.ttsUrl | quote }}
- name: VOICE_OLLAMA_STT_MODEL
  value: {{ .Values.config.sttModel | quote }}
- name: VOICE_OLLAMA_TTS_MODEL
  value: {{ .Values.config.ttsModel | quote }}
- name: VOICE_OLLAMA_TTS_VOICE
  value: {{ .Values.config.ttsVoice | quote }}
- name: VOICE_STT_LANGUAGE
  value: {{ .Values.config.sttLanguage | quote }}
- name: VOICE_AUDIO_IN_SAMPLE_RATE
  value: {{ .Values.config.inSampleRate | quote }}
- name: VOICE_AUDIO_OUT_SAMPLE_RATE
  value: {{ .Values.config.outSampleRate | quote }}
- name: VOICE_AUDIO_CHANNELS
  value: {{ .Values.config.channels | quote }}
- name: VOICE_VAD_STOP_SECS
  value: {{ .Values.config.vadStopSecs | quote }}
- name: VOICE_WARM_GRACE_SECS
  value: {{ .Values.config.warmGraceSecs | quote }}
- name: VOICE_OPENCODE_URL
  value: {{ .Values.backends.opencodeUrl | quote }}
- name: VOICE_OPENCODE_MODEL
  value: {{ .Values.config.opencodeModel | quote }}
- name: VOICE_OPENCODE_TIMEOUT
  value: {{ .Values.config.opencodeTimeout | quote }}
- name: VOICE_OPENCODE_TITLE
  value: {{ .Values.config.opencodeTitle | quote }}
- name: VOICE_OPENCODE_DIRECTORY
  value: {{ .Values.config.opencodeDirectory | quote }}
{{- end -}}
