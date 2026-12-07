<script setup lang="ts">
import { onBeforeUnmount, useId } from 'vue'
import { X } from 'lucide-vue-next'

withDefaults(defineProps<{ title: string; maxWidth?: number }>(), { maxWidth: 680 })
const emit = defineEmits<{ close: [] }>()
const label = useId()
const opener = document.activeElement

onBeforeUnmount(() => {
  requestAnimationFrame(() => {
    if (opener instanceof HTMLElement && opener.isConnected && document.activeElement === document.body)
      opener.focus()
  })
})
</script>

<template>
  <VDialog
    :model-value="true"
    :max-width="maxWidth"
    scrollable
    :aria-labelledby="label"
    @update:model-value="!$event && emit('close')"
  >
    <VCard class="dialog-card">
      <VCardTitle tag="header" class="dialog-title">
        <h2 :id="label">{{ title }}</h2>
        <VBtn type="button" icon variant="text" size="small" aria-label="关闭" @click="emit('close')">
          <X />
        </VBtn>
      </VCardTitle>
      <VCardText class="dialog-content"><slot /></VCardText>
    </VCard>
  </VDialog>
</template>
