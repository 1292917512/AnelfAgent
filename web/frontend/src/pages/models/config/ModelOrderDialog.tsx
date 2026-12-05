import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { closestCenter, DndContext, KeyboardSensor, PointerSensor, useSensor, useSensors } from "@dnd-kit/core";
import { arrayMove, SortableContext, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import axios from "axios";
import { ArrowDown, ArrowUp, GripVertical } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button, Modal } from "@/components/ui";
import { useDialogSession } from "@/hooks/useDialogSession";
import { apiErrorMessage, providersApi } from "@/lib/api";
import type { ModelConfig } from "@/lib/types";
import { cn } from "@/lib/utils";

function OrderRow({ id, index, count, disabled, onMove }: {
  id: string; index: number; count: number; disabled: boolean; onMove: (from: number, to: number) => void;
}) {
  const { t } = useTranslation("models");
  const { setNodeRef, setActivatorNodeRef, transform, transition, isDragging, attributes, listeners } = useSortable({ id, disabled });
  return <li ref={setNodeRef} style={{ transform: CSS.Transform.toString(transform), transition }}
    className={cn("relative flex items-center gap-1 rounded-lg border border-border bg-elevated px-1 py-1 sm:gap-2",
      isDragging && "z-10 border-accent shadow-lg")}>
    <Button ref={setActivatorNodeRef} {...attributes} {...listeners} variant="ghost" size="icon"
      disabled={disabled} className="shrink-0 touch-none cursor-grab active:cursor-grabbing pointer-coarse:size-11"
      title={t("dragModel", { name: id })}><GripVertical size={16} /></Button>
    <span className="min-w-0 flex-1 break-all text-sm font-medium text-heading">{id}</span>
    <Button variant="ghost" size="icon" className="shrink-0 pointer-coarse:size-11" disabled={disabled || index === 0}
      onClick={() => onMove(index, index - 1)} title={t("moveModelUp", { name: id })}><ArrowUp size={15} /></Button>
    <Button variant="ghost" size="icon" className="shrink-0 pointer-coarse:size-11" disabled={disabled || index === count - 1}
      onClick={() => onMove(index, index + 1)} title={t("moveModelDown", { name: id })}><ArrowDown size={15} /></Button>
  </li>;
}

export default function ModelOrderDialog({ providerId, models, reload, onClose }: {
  providerId: string; models: ModelConfig[]; reload: () => Promise<ModelConfig[]>; onClose: () => void;
}) {
  const { t } = useTranslation(["models", "common"]);
  const session = useDialogSession(onClose);
  const client = useQueryClient();
  const [base, setBase] = useState(() => models.map(m => m.id));
  const [order, setOrder] = useState(base);
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }));

  const save = useMutation({
    mutationFn: async () => {
      try {
        await providersApi.setModelOrder(providerId, base, order);
      } catch (error) {
        if (!axios.isAxiosError(error) || error.response?.status !== 409) throw error;
        const latest = (await reload()).map(m => m.id);
        setBase(latest);
        setOrder(latest);
        throw error;
      }
    },
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["providerModels", providerId] });
      session.close();
    },
  });
  const move = (from: number, to: number) => {
    if (save.isPending || from === to || from < 0 || to < 0 || to >= order.length) return;
    save.reset();
    setOrder(arrayMove(order, from, to));
  };
  return <Modal {...session.surfaceProps} onClose={session.close} dismissible={!save.isPending} title={t("reorderModels")}
    footer={<>
      <Button onClick={session.close} disabled={save.isPending}>{t("common:cancel")}</Button>
      <Button variant="primary" onClick={() => save.mutate()} loading={save.isPending}
        disabled={order.every((id, index) => id === base[index])}>{t("common:save")}</Button>
    </>}>
    <p className="mb-3 text-sm text-muted">{t("modelOrderHint")}</p>
    <DndContext sensors={sensors} collisionDetection={closestCenter} accessibility={{
      screenReaderInstructions: { draggable: t("orderKeyboard") },
      announcements: {
        onDragStart: ({ active }) => t("orderPicked", { name: active.id }),
        onDragOver: ({ over }) => over ? t("orderPosition", { position: order.indexOf(String(over.id)) + 1, total: order.length }) : undefined,
        onDragEnd: ({ active }) => t("orderDropped", { name: active.id }),
        onDragCancel: () => t("orderCancelled"),
      },
    }} onDragEnd={({ active, over }) => {
      if (over) move(order.indexOf(String(active.id)), order.indexOf(String(over.id)));
    }}>
      <SortableContext items={order} strategy={verticalListSortingStrategy}>
        <ol aria-label={t("modelList")} className="space-y-1.5">
          {order.map((id, index) => <OrderRow key={id} id={id} index={index} count={order.length}
            disabled={save.isPending} onMove={move} />)}
        </ol>
      </SortableContext>
    </DndContext>
    {save.error && <p role="alert" className="mt-3 text-sm text-danger">{
      axios.isAxiosError(save.error) && save.error.response?.status === 409
        ? t("orderChanged") : apiErrorMessage(save.error, t("common:requestFailed"))
    }</p>}
  </Modal>;
}
