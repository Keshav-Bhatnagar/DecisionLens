import type { LiveCostReceiptItem, LiveCostReceiptResponse } from "./api";

const WEEKS_PER_MONTH = 4.33;

export interface SavingsModel {
  archetype?: string;
  submode?: string;
  currency_symbol?: string;
  winner_label?: string;
  baseline_label?: string;
  trip_reduction_ratio?: number;
  ev_kwh_per_100km?: number;
  electricity_rate_per_kwh?: number;
  recommended_mileage_km_per_l?: number;
  avg_speed_kmh?: number;
  co2_kg_per_litre?: number;
  grid_co2_kg_per_kwh?: number;
  horizon_months?: number;
  hourly_rate?: number;
  avoided_nodes?: number;
  watts_per_node?: number;
  hours_per_month?: number;
  transport_verified?: boolean;
  money_verified?: boolean;
  time_verified?: boolean;
}

export interface ComputedLedgerView {
  items: LiveCostReceiptItem[];
  summary_label: string;
  summary_value: string;
}

export function formatCompactCurrency(
  amount: number,
  currencySymbol = "₹",
  suffix = ""
): string {
  const sign = amount < 0 ? "-" : "";
  const absVal = Math.abs(amount);

  if (currencySymbol === "₹") {
    if (absVal >= 10_000_000) {
      return `${sign}₹${(absVal / 10_000_000).toFixed(2)} Cr${suffix}`;
    }
    if (absVal >= 100_000) {
      return `${sign}₹${(absVal / 100_000).toFixed(2)} Lakh${suffix}`;
    }
    const rounded = Math.round(absVal);
    return `${sign}₹${rounded.toLocaleString("en-IN")}${suffix}`;
  }

  if (absVal >= 1_000_000) {
    return `${sign}${currencySymbol}${(absVal / 1_000_000).toFixed(2)}M${suffix}`;
  }
  const rounded = Math.round(absVal);
  return `${sign}${currencySymbol}${rounded.toLocaleString("en-US")}${suffix}`;
}

function formatNum(val: number, decimals = 1): string {
  if (Math.abs(val - Math.round(val)) < 0.05) {
    return Math.round(val).toLocaleString("en-US");
  }
  return val.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

/**
 * Pure deterministic recalculation of the field-adaptive Smart Decision Ledger
 * matching backend `smart_ledger.compute_ledger_from_model` formula-for-formula.
 */
export function recomputeSmartLedger(
  receipt: LiveCostReceiptResponse,
  calValues: Record<string, number>
): ComputedLedgerView {
  const model = receipt.savings_model as SavingsModel | undefined;
  if (!model || !model.archetype) {
    return {
      items: receipt.items || [],
      summary_label: receipt.summary_label || "Cross-Stage Outlook",
      summary_value: receipt.summary_value || "",
    };
  }

  const getVal = (key: string, fallback: number): number => {
    if (typeof calValues[key] === "number" && !Number.isNaN(calValues[key])) {
      return calValues[key];
    }
    const ctrl = (receipt.calibrator_controls || []).find((c) => c.key === key);
    return ctrl ? ctrl.value : fallback;
  };

  const archetype = model.archetype;
  const submode = model.submode || "standard";
  const sym = model.currency_symbol || "₹";
  const winnerLabel = model.winner_label || receipt.recommended_option || "Recommended";
  const baselineLabel = model.baseline_label || receipt.runner_up_option || "Runner-Up";

  const resolvedCount = receipt.stage_connection?.stage2_resolved_gaps ?? 0;
  const openCount = receipt.stage_connection?.stage2_open_gaps ?? 0;
  const totalGaps = resolvedCount + openCount;
  const winnerScore = receipt.stage_connection?.stage3_score;
  const existingGuardrail = (receipt.items || []).find((i) => i.pillar_key === "guardrail");

  let items: LiveCostReceiptItem[] = [];
  let summaryLabel = receipt.summary_label;
  let summaryValue = receipt.summary_value;

  if (archetype === "transport_commute_ev") {
    const dist = getVal("distance_km", 30);
    const days = getVal("days_per_month", 22);
    const mileage = Math.max(1, getVal("mileage_km_per_l", 15));
    const fuelPrice = getVal("fuel_price_per_l", sym === "₹" ? 102 : 3.8);

    const ratio = model.trip_reduction_ratio ?? 1.0;
    const evKwhPer100 = model.ev_kwh_per_100km ?? 14.0;
    const elecRate = model.electricity_rate_per_kwh ?? 8.0;
    const recMileage = Math.max(mileage, model.recommended_mileage_km_per_l ?? mileage);
    const avgSpeed = Math.max(5, model.avg_speed_kmh ?? 30);
    const co2PerL = model.co2_kg_per_litre ?? 2.31;
    const gridCo2 = model.grid_co2_kg_per_kwh ?? 0.71;
    const horizon = Math.max(1, Math.round(model.horizon_months ?? 12));

    const monthlyKm = dist * days;
    const annualKm = monthlyKm * horizon;
    const transportStatus: "verified" | "context" = model.transport_verified ? "verified" : "context";

    let fuelSavedL = 0;
    let grossFuelSpend = 0;
    let evCost = 0;
    let netMoneyMo = 0;
    let netCo2Mo = 0;
    let distValue = "";
    let distFormula = "";
    let fuelValue = "";
    let fuelFormula = "";
    let co2Value = "";
    let co2Formula = "";
    let moneyFormula = "";
    let timeApplicable = false;
    let timeVal = "";
    let timeFormula = "";

    if (submode === "ev_switch") {
      fuelSavedL = monthlyKm / mileage;
      grossFuelSpend = fuelSavedL * fuelPrice;
      const evKwh = (monthlyKm / 100) * evKwhPer100;
      evCost = evKwh * elecRate;
      netMoneyMo = grossFuelSpend - evCost;
      netCo2Mo = Math.max(0, fuelSavedL * co2PerL - evKwh * gridCo2);

      distValue = `${formatNum(monthlyKm, 0)} km/mo fossil-free`;
      distFormula = `${formatNum(dist)} km × ${Math.round(days)} days = ${formatNum(monthlyKm, 0)} km/mo shifted off petrol/diesel`;
      fuelValue = `${formatNum(fuelSavedL)} L petrol saved`;
      fuelFormula = `${formatNum(monthlyKm, 0)} km ÷ ${formatNum(mileage)} km/L = ${formatNum(fuelSavedL)} L/mo (vs ${formatNum(evKwh)} kWh EV)`;
      co2Value = `${formatNum(netCo2Mo)} kg CO₂e/mo`;
      co2Formula = `(${formatNum(fuelSavedL)} L × ${co2PerL}) − (${formatNum(evKwh)} kWh × ${gridCo2}) = ${formatNum(netCo2Mo)} kg/mo (${formatNum(netCo2Mo * horizon, 0)} kg/yr)`;
      moneyFormula = `Fuel ${formatCompactCurrency(grossFuelSpend, sym)} − EV Power ${formatCompactCurrency(evCost, sym)} = ${formatCompactCurrency(netMoneyMo, sym, "/mo")}`;
    } else if (submode === "trip_reduction") {
      const savedKmMo = monthlyKm * ratio;
      fuelSavedL = savedKmMo / mileage;
      netMoneyMo = fuelSavedL * fuelPrice;
      grossFuelSpend = netMoneyMo;
      netCo2Mo = fuelSavedL * co2PerL;
      const hoursSavedMo = savedKmMo / avgSpeed;

      distValue = `${formatNum(savedKmMo, 0)} km/mo avoided`;
      distFormula = `${formatNum(dist)} km × ${Math.round(days)} days × ${Math.round(ratio * 100)}% reduction = ${formatNum(savedKmMo, 0)} km/mo (${formatNum(savedKmMo * horizon, 0)} km/yr)`;
      fuelValue = `${formatNum(fuelSavedL)} L fuel/mo`;
      fuelFormula = `${formatNum(savedKmMo, 0)} km saved ÷ ${formatNum(mileage)} km/L = ${formatNum(fuelSavedL)} L/mo`;
      co2Value = `${formatNum(netCo2Mo)} kg CO₂e/mo`;
      co2Formula = `${formatNum(fuelSavedL)} L × ${co2PerL} kg/L = ${formatNum(netCo2Mo)} kg/mo (${formatNum(netCo2Mo * horizon, 0)} kg/yr)`;
      moneyFormula = `${formatNum(fuelSavedL)} L × ${formatCompactCurrency(fuelPrice, sym)}/L = ${formatCompactCurrency(netMoneyMo, sym, "/mo")}`;
      timeApplicable = true;
      timeVal = `${formatNum(hoursSavedMo)} hrs/mo reclaimed`;
      timeFormula = `${formatNum(savedKmMo, 0)} km ÷ ${formatNum(avgSpeed, 0)} km/h avg commute = ${formatNum(hoursSavedMo)} hrs/mo`;
    } else {
      const baseFuelL = monthlyKm / mileage;
      const recFuelL = monthlyKm / recMileage;
      fuelSavedL = Math.max(0, baseFuelL - recFuelL);
      grossFuelSpend = baseFuelL * fuelPrice;
      evCost = recFuelL * fuelPrice;
      netMoneyMo = fuelSavedL * fuelPrice;
      netCo2Mo = fuelSavedL * co2PerL;

      distValue = `${formatNum(annualKm, 0)} km/yr cleaner`;
      distFormula = `${formatNum(dist)} km × ${Math.round(days)} days × ${horizon} mo driven at higher efficiency (${formatNum(recMileage)} vs ${formatNum(mileage)} km/L)`;
      fuelValue = `${formatNum(fuelSavedL)} L/mo saved`;
      fuelFormula = `(${formatNum(monthlyKm, 0)}÷${formatNum(mileage)}) − (${formatNum(monthlyKm, 0)}÷${formatNum(recMileage)}) = ${formatNum(fuelSavedL)} L/mo`;
      co2Value = `${formatNum(netCo2Mo)} kg CO₂e/mo`;
      co2Formula = `${formatNum(fuelSavedL)} L × ${co2PerL} kg/L = ${formatNum(netCo2Mo)} kg/mo (${formatNum(netCo2Mo * horizon, 0)} kg/yr)`;
      moneyFormula = `${formatNum(fuelSavedL)} L × ${formatCompactCurrency(fuelPrice, sym)}/L = ${formatCompactCurrency(netMoneyMo, sym, "/mo")}`;
    }

    const netMoneyYr = netMoneyMo * horizon;
    items = [
      {
        pillar_key: "money",
        item_name: `Money Saved (${winnerLabel} vs ${baselineLabel})`,
        category: "Money Saved",
        value_display: `${formatCompactCurrency(netMoneyMo, sym, "/mo")} (${formatCompactCurrency(netMoneyYr, sym, "/yr")})`,
        baseline_value: formatCompactCurrency(grossFuelSpend, sym, "/mo"),
        recommended_value: formatCompactCurrency(evCost, sym, "/mo"),
        proof_formula: moneyFormula,
        is_applicable: true,
        status: transportStatus,
        source_stage: "Stage 1-3",
      },
      {
        pillar_key: "distance",
        item_name: "Distance & Travel Saved",
        category: "Distance & Travel",
        value_display: distValue,
        baseline_value: `${formatNum(monthlyKm, 0)} km/mo ICE`,
        recommended_value: `${formatNum(monthlyKm * (submode === "ev_switch" ? 0 : 1 - ratio), 0)} km/mo ICE`,
        proof_formula: distFormula,
        is_applicable: true,
        status: transportStatus,
        source_stage: "Stage 1-2",
      },
      {
        pillar_key: "fuel_energy",
        item_name: "Fuel Saved",
        category: "Fuel & Energy",
        value_display: fuelValue,
        baseline_value: `${formatNum(monthlyKm / mileage)} L/mo`,
        recommended_value: submode !== "efficiency_upgrade" ? "EV / Reduced Fuel" : `${formatNum(monthlyKm / recMileage)} L/mo`,
        proof_formula: fuelFormula,
        is_applicable: true,
        status: transportStatus,
        source_stage: "Stage 2-3",
      },
      {
        pillar_key: "environment",
        item_name: "Environment Harm Prevented",
        category: "Environment (CO₂e)",
        value_display: co2Value,
        baseline_value: `${formatNum((monthlyKm / mileage) * co2PerL)} kg/mo`,
        recommended_value: `${formatNum(Math.max(0, (monthlyKm / mileage) * co2PerL - netCo2Mo))} kg/mo`,
        proof_formula: co2Formula,
        is_applicable: true,
        status: transportStatus,
        source_stage: "Stage 3",
      },
    ];
    if (timeApplicable) {
      items.splice(1, 0, {
        pillar_key: "time",
        item_name: "Commute Time Saved",
        category: "Time & Effort",
        value_display: timeVal,
        baseline_value: `${formatNum(monthlyKm / avgSpeed)} hrs/mo`,
        recommended_value: `${formatNum((monthlyKm * (1 - ratio)) / avgSpeed)} hrs/mo`,
        proof_formula: timeFormula,
        is_applicable: true,
        status: transportStatus,
        source_stage: "Stage 2",
      });
    }
    summaryLabel = `Savings If You Choose ${winnerLabel} (${horizon} Mo)`;
    summaryValue = `${formatCompactCurrency(netMoneyYr, sym)} · ${formatNum(netCo2Mo * horizon, 0)} kg CO₂e cut`;
  } else {
    const baseMo = getVal("baseline_monthly_cost", 25000);
    const recMo = getVal("recommended_monthly_cost", 0);
    const engHrsWk = getVal("eng_hours_saved_weekly", 4);
    const horizon = Math.max(1, Math.round(getVal("horizon_months", 12)));

    const hourlyRate = model.hourly_rate ?? (sym === "₹" ? 1800 : 85);
    const avoidedNodes = model.avoided_nodes ?? 0;
    const wattsPerNode = model.watts_per_node ?? 120;
    const gridCo2 = model.grid_co2_kg_per_kwh ?? 0.71;
    const hrsPerMo = model.hours_per_month ?? 720;

    const directMo = baseMo - recMo;
    const directTotal = directMo * horizon;
    const totalHoursSaved = engHrsWk * WEEKS_PER_MONTH * horizon;
    const engValueTotal = totalHoursSaved * hourlyRate;
    const combinedTotal = directTotal + engValueTotal;
    const pctSaved = baseMo > 0 ? ((baseMo - recMo) / baseMo) * 100 : 0;

    const engSprintsLabel = `${formatNum(totalHoursSaved, 0)} hrs (${formatNum(totalHoursSaved / 40)} wks)`;
    const moneyStatus: "verified" | "context" = model.money_verified ? "verified" : "context";
    const timeStatus: "verified" | "context" = model.time_verified && engHrsWk > 0 ? "verified" : "context";

    if (archetype === "business_profit_finance") {
      items = [
        {
          pillar_key: "company_profit",
          item_name: "Net Profit Gain to Company",
          category: "Company Profit",
          value_display: `+${formatCompactCurrency(combinedTotal, sym)} (${formatNum(pctSaved, 0)}% cost cut)`,
          baseline_value: formatCompactCurrency(baseMo * horizon, sym),
          recommended_value: formatCompactCurrency(recMo * horizon, sym),
          proof_formula: `Cash ${formatCompactCurrency(directTotal, sym)} + Productivity ${formatCompactCurrency(engValueTotal, sym)} = +${formatCompactCurrency(combinedTotal, sym)} EBITDA upside over ${horizon} mo`,
          is_applicable: true,
          status: moneyStatus,
          source_stage: "Stage 1-3",
        },
        {
          pillar_key: "money",
          item_name: "Direct Operating Spend Saved",
          category: "Cash Flow",
          value_display: `${formatCompactCurrency(directTotal, sym)} (${formatCompactCurrency(directMo, sym, "/mo")})`,
          baseline_value: formatCompactCurrency(baseMo, sym, "/mo"),
          recommended_value: formatCompactCurrency(recMo, sym, "/mo"),
          proof_formula: `(${formatCompactCurrency(baseMo, sym)} − ${formatCompactCurrency(recMo, sym)}) × ${horizon} mo = ${formatCompactCurrency(directTotal, sym)}`,
          is_applicable: true,
          status: moneyStatus,
          source_stage: "Stage 1-2",
        },
        {
          pillar_key: "time",
          item_name: "Team Capacity Reclaimed",
          category: "Time & Output",
          value_display: engSprintsLabel,
          baseline_value: "Manual Overhead",
          recommended_value: `-${formatNum(engHrsWk)} hrs/wk`,
          proof_formula: `${formatNum(engHrsWk)} hrs/wk × ${WEEKS_PER_MONTH} wks/mo × ${horizon} mo = ${formatNum(totalHoursSaved, 0)} hrs`,
          is_applicable: true,
          status: timeStatus,
          source_stage: "Stage 2-3",
        },
      ];
      summaryLabel = `Company Profit Impact If Chosen (${horizon} Mo)`;
      summaryValue = formatCompactCurrency(combinedTotal, sym);
    } else {
      items = [
        {
          pillar_key: "money",
          item_name:
            archetype === "software_infra_cost"
              ? "Infra & Profit Value Saved"
              : "Cost & Risk Exposure Saved",
          category: "Money & Profit",
          value_display: `${formatCompactCurrency(directTotal, sym)} cash (${formatCompactCurrency(combinedTotal, sym)} total)`,
          baseline_value: formatCompactCurrency(baseMo * horizon, sym),
          recommended_value: formatCompactCurrency(recMo * horizon, sym),
          proof_formula: `(${formatCompactCurrency(baseMo, sym)} − ${formatCompactCurrency(recMo, sym)}) × ${horizon} mo = ${formatCompactCurrency(directTotal, sym)} + ${formatNum(totalHoursSaved, 0)}h × ${formatCompactCurrency(hourlyRate, sym)}/h`,
          is_applicable: true,
          status: moneyStatus,
          source_stage: "Stage 1-3",
        },
        {
          pillar_key: "time",
          item_name:
            archetype === "software_infra_cost"
              ? "Engineering Velocity Reclaimed"
              : "Cycle Time & Effort Saved",
          category: "Time & Effort",
          value_display: engSprintsLabel,
          baseline_value: "Higher Maint Overhead",
          recommended_value: `-${formatNum(engHrsWk)} hrs/wk ops`,
          proof_formula: `${formatNum(engHrsWk)} hrs/wk × ${WEEKS_PER_MONTH} wks/mo × ${horizon} mo = ${formatNum(totalHoursSaved, 0)} hrs saved`,
          is_applicable: true,
          status: timeStatus,
          source_stage: "Stage 2-3",
        },
      ];

      if (avoidedNodes > 0 && wattsPerNode > 0) {
        const kwhMo = (avoidedNodes * wattsPerNode * hrsPerMo) / 1000;
        const co2Mo = kwhMo * gridCo2;
        items.push({
          pillar_key: "fuel_energy",
          item_name: "Server Compute Energy Saved",
          category: "Infra Energy",
          value_display: `${formatNum(kwhMo)} kWh/mo server draw avoided`,
          baseline_value: `${avoidedNodes} Extra Node(s)`,
          recommended_value: "Consolidated Tier",
          proof_formula: `${avoidedNodes} avoided cluster node × ${Math.round(wattsPerNode)}W × ${Math.round(hrsPerMo)}h ÷ 1,000 = ${formatNum(kwhMo)} kWh/mo (${formatNum(kwhMo * horizon, 0)} kWh/${horizon}mo)`,
          is_applicable: true,
          status: "context",
          source_stage: "Stage 2",
        });
        items.push({
          pillar_key: "environment",
          item_name: "Cloud Carbon Harm Prevented",
          category: "Environment (CO₂e)",
          value_display: `${formatNum(co2Mo)} kg CO₂e/mo (${formatNum(co2Mo * horizon, 0)} kg)`,
          baseline_value: `${formatNum(co2Mo)} kg/mo`,
          recommended_value: "0 kg extra tier",
          proof_formula: `${formatNum(kwhMo)} kWh/mo × ${gridCo2} kg CO₂e/kWh (CEA grid factor) = ${formatNum(co2Mo)} kg/mo`,
          is_applicable: true,
          status: "context",
          source_stage: "Stage 3",
        });
      }

      summaryLabel = `Total Value If You Choose ${winnerLabel} (${horizon} Mo)`;
      summaryValue = formatCompactCurrency(combinedTotal, sym);
    }
  }

  if (existingGuardrail) {
    items.push(existingGuardrail);
  } else {
    const scoreStr = winnerScore !== null && winnerScore !== undefined ? ` · Score ${winnerScore}/100` : "";
    items.push({
      pillar_key: "guardrail",
      item_name: "Stage 3 Evidence & Risk Guardrail",
      category: "Verification & Risk",
      value_display: `${resolvedCount}/${totalGaps} Gaps Cleared${scoreStr}`,
      baseline_value: `${openCount} Open Gaps`,
      recommended_value: winnerLabel,
      proof_formula: `Backed by ${receipt.stage_connection?.stage2_facts_count ?? 0} structured Stage 2 facts, ${resolvedCount} resolved unknowns`,
      is_applicable: true,
      status: openCount === 0 ? "verified" : "gap_pending",
      source_stage: "Stage 3",
    });
  }

  return {
    items: items.slice(0, 6),
    summary_label: summaryLabel,
    summary_value: summaryValue,
  };
}
