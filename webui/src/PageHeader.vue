<script setup lang="ts">
defineProps<{ title: string; description?: string }>()
</script>

<template>
  <header class="titlebar">
    <div>
      <h1>{{ title }}</h1>
      <p v-if="description || $slots.default" class="muted"><slot>{{ description }}</slot></p>
    </div>
    <div v-if="$slots.actions" class="page-header-actions"><slot name="actions" /></div>
  </header>
</template>

<style scoped>
p {
  margin-block-start: 4px;
  font-size: 0.875rem;
}
p :slotted(a) {
  color: var(--accent);
}
.page-header-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
</style>
