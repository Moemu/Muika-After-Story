<script setup lang="ts">
defineProps<{ title: string; description?: string }>()
</script>

<template>
  <VCard tag="article" variant="outlined" class="catalog-item">
    <div class="catalog-item-header">
      <div class="catalog-item-icon" aria-hidden="true"><slot name="icon" /></div>
      <div class="catalog-item-heading">
        <h2>{{ title }}</h2>
        <slot name="subtitle" />
      </div>
      <div v-if="$slots.control" class="catalog-item-control"><slot name="control" /></div>
    </div>
    <div v-if="$slots.labels" class="catalog-item-labels"><slot name="labels" /></div>
    <p v-if="description" class="catalog-item-description">{{ description }}</p>
    <slot />
    <div v-if="$slots.actions" class="catalog-item-actions"><slot name="actions" /></div>
  </VCard>
</template>

<style scoped>
.catalog-item.v-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
  padding: 16px;
  border-color: var(--line);
  border-radius: 14px;
  background: var(--bg);
  overflow-wrap: anywhere;
}
.catalog-item-header {
  display: flex;
  align-items: center;
  gap: 12px;
}
.catalog-item-icon {
  display: grid;
  flex: 0 0 44px;
  height: 44px;
  place-items: center;
  border-radius: 10px;
  background: var(--wash);
  color: var(--accent);
}
.catalog-item-icon :slotted(svg) {
  width: 22px;
  height: 22px;
}
.catalog-item-heading {
  display: grid;
  flex: 1;
  gap: 4px;
  min-width: 0;
}
.catalog-item-heading h2 {
  font-size: 1.08rem;
  line-height: 1.4;
}
.catalog-item-control {
  flex: none;
}
.catalog-item-labels {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.catalog-item-labels:empty {
  display: none;
}
.catalog-item-labels :slotted(.v-chip) {
  color: var(--fg);
  border-color: var(--line);
  background: var(--wash);
}
.catalog-item-description {
  color: var(--muted);
  font-size: 0.875rem;
  line-height: 1.55;
}
.catalog-item-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  align-items: center;
  gap: 8px;
  margin-block-start: auto;
  padding-block-start: 4px;
}
</style>
