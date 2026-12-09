import { CheckIcon } from "lucide-react";
import * as React from "react";
import { cn } from "@/lib/utils";

type StepState = "completed" | "active" | "inactive";
type Orientation = "horizontal" | "vertical";

type StepperContextValue = {
  value: number;
  onValueChange?: (step: number) => void;
  orientation: Orientation;
};

const StepperContext = React.createContext<StepperContextValue | null>(null);

type StepperItemContextValue = {
  step: number;
  state: StepState;
  disabled: boolean;
};

const StepperItemContext = React.createContext<StepperItemContextValue | null>(
  null,
);

function useStepper() {
  const context = React.useContext(StepperContext);
  if (!context) throw new Error("Stepper parts must be used within <Stepper>.");
  return context;
}

function useStepperItem() {
  const context = React.useContext(StepperItemContext);
  if (!context) {
    throw new Error("Stepper item parts must be used within <StepperItem>.");
  }
  return context;
}

export function Stepper({
  value: valueProp,
  defaultValue = 1,
  onValueChange,
  orientation = "horizontal",
  className,
  ...props
}: Omit<React.ComponentProps<"ol">, "defaultValue"> & {
  /** The active step, starting at 1. Earlier steps show as completed. */
  value?: number;
  defaultValue?: number;
  /** Called when a step trigger is clicked. */
  onValueChange?: (step: number) => void;
  orientation?: Orientation;
}): React.ReactElement {
  const [internalValue, setInternalValue] = React.useState(defaultValue);
  const value = valueProp ?? internalValue;

  const handleValueChange = (step: number) => {
    if (valueProp === undefined) setInternalValue(step);
    onValueChange?.(step);
  };

  return (
    <StepperContext.Provider
      value={{ onValueChange: handleValueChange, orientation, value }}
    >
      <ol
        className={cn(
          "group/stepper flex w-full",
          orientation === "horizontal" ? "items-start" : "flex-col",
          className,
        )}
        data-orientation={orientation}
        data-slot="stepper"
        {...props}
      />
    </StepperContext.Provider>
  );
}

export function StepperItem({
  step,
  completed,
  disabled = false,
  className,
  ...props
}: React.ComponentProps<"li"> & {
  step: number;
  /** Force the completed state, e.g. for a step finished out of order. */
  completed?: boolean;
  disabled?: boolean;
}): React.ReactElement {
  const { value, orientation } = useStepper();
  const state: StepState =
    completed || step < value
      ? "completed"
      : step === value
        ? "active"
        : "inactive";

  return (
    <StepperItemContext.Provider value={{ disabled, state, step }}>
      <li
        aria-current={state === "active" ? "step" : undefined}
        className={cn(
          "group/step relative flex flex-1 last:flex-none",
          orientation === "horizontal"
            ? "flex-row items-start"
            : "flex-col items-stretch",
          className,
        )}
        data-disabled={disabled || undefined}
        data-slot="stepper-item"
        data-state={state}
        {...props}
      />
    </StepperItemContext.Provider>
  );
}

export function StepperTrigger({
  className,
  onClick,
  ...props
}: React.ComponentProps<"button">): React.ReactElement {
  const { onValueChange, orientation } = useStepper();
  const { step, disabled } = useStepperItem();

  return (
    <button
      className={cn(
        "flex shrink-0 cursor-pointer gap-2.5 rounded-lg text-start outline-none transition-opacity focus-visible:ring-2 focus-visible:ring-white/40 focus-visible:ring-offset-2 focus-visible:ring-offset-neutral-950 disabled:cursor-default disabled:opacity-50",
        orientation === "horizontal"
          ? "flex-col items-center text-center"
          : "items-start",
        className,
      )}
      data-slot="stepper-trigger"
      disabled={disabled}
      onClick={(e) => {
        onClick?.(e);
        if (!e.defaultPrevented) onValueChange?.(step);
      }}
      type="button"
      {...props}
    />
  );
}

export function StepperIndicator({
  className,
  children,
  ...props
}: React.ComponentProps<"span">): React.ReactElement {
  const { step, state } = useStepperItem();

  return (
    <span
      className={cn(
        "relative flex size-8 shrink-0 items-center justify-center rounded-full bg-white/[0.06] font-medium text-xs tabular-nums text-neutral-500 transition-all duration-200",
        "group-data-[state=active]/step:bg-white/[0.15] group-data-[state=active]/step:text-white group-data-[state=active]/step:ring-4 group-data-[state=active]/step:ring-white/[0.06]",
        "group-data-[state=completed]/step:bg-white group-data-[state=completed]/step:text-neutral-950",
        className,
      )}
      data-slot="stepper-indicator"
      {...props}
    >
      {children ??
        (state === "completed" ? (
          <CheckIcon aria-hidden="true" className="size-3.5 stroke-[2.5]" />
        ) : (
          step
        ))}
    </span>
  );
}

export function StepperTitle({
  className,
  ...props
}: React.ComponentProps<"span">): React.ReactElement {
  return (
    <span
      className={cn(
        "block text-sm font-medium text-neutral-500 transition-colors group-data-[state=active]/step:text-white group-data-[state=completed]/step:text-neutral-200",
        className,
      )}
      data-slot="stepper-title"
      {...props}
    />
  );
}

export function StepperDescription({
  className,
  ...props
}: React.ComponentProps<"span">): React.ReactElement {
  return (
    <span
      className={cn(
        "block text-xs text-neutral-500 transition-colors group-data-[state=active]/step:text-neutral-400",
        className,
      )}
      data-slot="stepper-description"
      {...props}
    />
  );
}

export function StepperSeparator({
  className,
  ...props
}: React.ComponentProps<"span">): React.ReactElement {
  const { orientation } = useStepper();

  return (
    <span
      aria-hidden="true"
      className={cn(
        "bg-white/[0.08] transition-colors group-last/step:hidden group-data-[state=completed]/step:bg-white/35",
        orientation === "horizontal"
          ? "mx-3 mt-4 h-px flex-1"
          : "my-1.5 ms-4 min-h-6 w-px flex-1",
        className,
      )}
      data-slot="stepper-separator"
      {...props}
    />
  );
}

export default Stepper;
