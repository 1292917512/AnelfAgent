export const memoryTypes = ["semantic", "episodic", "permanent", "reflection", "entity"] as const;
type MemoryType = typeof memoryTypes[number];

export function memoryType(value: string | null) {
  return memoryTypes.find(type => type === value);
}

export const typeColor: Record<MemoryType, string> = {
  semantic: "bg-accent",
  episodic: "bg-accent2",
  permanent: "bg-amber-500",
  reflection: "bg-violet-400",
  entity: "bg-sky-400",
};
