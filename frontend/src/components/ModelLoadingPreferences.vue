<script setup lang="ts">
import { onMounted, ref } from "vue";
import { getModelCatalogTree } from "@/api/modelCatalog";
import { getModelLoading, setModelLoading } from "@/api/system";

const preferred = ref("");
const models = ref<string[]>([]);
const saving = ref(false);
const error = ref("");

onMounted(async () => {
  try {
    const [preferences, catalog] = await Promise.all([getModelLoading(), getModelCatalogTree()]);
    preferred.value = preferences.preferred_model_id ?? "";
    models.value = catalog.map((item) => item.model.model_id);
  } catch {
    error.value = "启动预加载设置读取失败";
  }
});

async function save(value: string) {
  const previous = preferred.value;
  preferred.value = value;
  saving.value = true;
  try {
    await setModelLoading(value || null);
    error.value = "";
  } catch {
    preferred.value = previous;
    error.value = "启动预加载设置保存失败";
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <section class="bg-card rounded-card border border-border px-4 py-3 space-y-2">
    <label for="startup-model" class="text-[13px] font-semibold text-foreground">启动预加载模型</label>
    <select id="startup-model" :value="preferred" :disabled="saving"
      class="w-full rounded border border-border bg-card px-3 py-2 text-sm text-foreground"
      @change="save(($event.target as HTMLSelectElement).value)">
      <option value="">自动：上次使用的模型</option>
      <option v-for="model in models" :key="model" :value="model">{{ model }}</option>
    </select>
    <p class="text-xs text-muted-fg">下次启动时在后台加载；无使用记录时加载 neuro2。</p>
    <p v-if="error" role="alert" class="text-xs text-red-500">{{ error }}</p>
  </section>
</template>
