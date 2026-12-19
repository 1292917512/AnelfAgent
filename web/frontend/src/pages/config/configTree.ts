import type { ConfigMetaGroup, ConfigMetaItem } from "@/lib/types";

export interface ConfigSectionNode extends ConfigMetaGroup {
  label: string;
  moduleLabel: string;
}

export interface ConfigModuleNode {
  module: string;
  label: string;
  sections: ConfigSectionNode[];
}

type Labels = { modules?: Record<string, string>; sections?: Record<string, string> };

function orderOf(labels: Record<string, string> = {}) {
  const positions = new Map(Object.keys(labels).map((key, index) => [key, index]));
  return (key: string) => positions.get(key) ?? positions.size;
}

/** 目录、检索和深链使用同一份本地化元数据。索引不读取配置值。 */
export function configCatalog(groups: ConfigMetaGroup[], labels: Labels = {}) {
  const modules = new Map<string, ConfigModuleNode>();
  for (const group of groups) {
    const name = group.group.includes("/") ? group.group.split("/")[0]! : "other";
    const module: ConfigModuleNode = modules.get(name) ?? { module: name, label: labels.modules?.[name] ?? name, sections: [] };
    const label = labels.sections?.[group.group] ?? group.group.split("/").pop() ?? group.group;
    module.sections.push({ ...group, label, moduleLabel: module.label });
    modules.set(name, module);
  }

  const moduleOrder = orderOf(labels.modules);
  const sectionOrder = orderOf(labels.sections);
  const tree = [...modules.values()].sort((a, b) => moduleOrder(a.module) - moduleOrder(b.module));
  const sections = tree.flatMap((module) =>
    module.sections.sort((a, b) => sectionOrder(a.group) - sectionOrder(b.group)));
  const byGroup = new Map(sections.map((section) => [section.group, section]));
  const rows = sections.flatMap((section) => {
    const path = [section.moduleLabel, section.label, section.group].join(" ").toLowerCase();
    return section.items.map((item) => ({
      section, item,
      configured: item.value_source === "configured" || item.value_source === "environment",
      text: [path, item.key, item.title, item.description].join(" ").toLowerCase(),
    }));
  });
  const byKey = new Map(rows.map((row) => [row.item.key, row]));
  return {
    tree, byKey, byGroup, first: sections[0], total: rows.length,
    configured: rows.filter((row) => row.configured).length,
    search(query: string, configured: boolean) {
      const terms = query.trim().toLowerCase().split(/\s+/);
      return rows.filter((row) => (!configured || row.configured) && terms.every((term) => row.text.includes(term)));
    },
  };
}

export type ConfigMatch = { section: ConfigSectionNode; item: ConfigMetaItem };
