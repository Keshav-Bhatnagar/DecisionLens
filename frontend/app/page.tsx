"use client";

import React, { useState, useEffect, useRef } from "react";
import Link from "next/link";
import dynamic from "next/dynamic";
import { useRouter } from "next/navigation";
import { getMe, User } from "@/lib/api";
import { motion } from "framer-motion";
import BrandLogo from "@/components/BrandLogo";
import ApertureToggle from "@/components/ApertureToggle";
import { useTheme } from "@/context/ThemeContext";

// Lazy-load the 3D scene with ssr: false
const TornDecisionCanvas = dynamic(
  () => import("@/components/TornDecisionCanvas"),
  {
    ssr: false,
    loading: () => (
      <div className="w-full h-[60vh] flex items-center justify-center font-courier text-xs tracking-widest text-[#596474]">
        Preparing reasoning canvas...
      </div>
    ),
  }
);

// Cases in action tab data
interface CaseActionData {
  id: string;
  tabLabel: string;
  category: string;
  question: string;
  flaggedAssumption: string;
  followUpQuestion: string;
  auditDetail: string;
}

const CASES_DATA: CaseActionData[] = [
  {
    id: "cloud",
    tabLabel: "Cloud",
    category: "INFRASTRUCTURE & ARCHITECTURE",
    question: "Should we migrate our core production infrastructure to the cloud?",
    flaggedAssumption:
      "“Cloud migration will directly reduce infrastructure spend within 12 months without increasing operational headcount.”",
    followUpQuestion:
      "What is the amortized cost when accounting for continuous data egress and managing dual-run cutover for 10 weeks with a 3-person SRE team?",
    auditDetail:
      "Telemetry audit shows 8,200 IOPS write bursts against GP3 limits. The true bottleneck is transactional lock contention, not server compute capacity.",
  },
  {
    id: "hire",
    tabLabel: "Hire",
    category: "TALENT & ORGANIZATIONAL DESIGN",
    question: "Which candidate best fits the technical lead role?",
    flaggedAssumption:
      "“Hiring an external enterprise lead will immediately establish engineering rigor faster than coaching our internal top performer.”",
    followUpQuestion:
      "How much execution velocity will be lost during the 4-month domain ramp-up window compared to elevating an existing engineer who already knows the legacy codebase?",
    auditDetail:
      "Historical onboarding metrics indicate domain ramp-up takes 120 days for distributed systems, introducing execution risk during the upcoming product milestone.",
  },
  {
    id: "launch",
    tabLabel: "Launch",
    category: "PRODUCT STRATEGY & GO-TO-MARKET",
    question: "Should we launch our B2B product MVP to enterprise clients this quarter?",
    flaggedAssumption:
      "“Early adopters will forgive the absence of enterprise role-based access control (RBAC) and audit logs if core workflows deliver value.”",
    followUpQuestion:
      "What percentage of targeted enterprise security officers will block vendor procurement immediately during SOC-2 compliance review?",
    auditDetail:
      "Security compliance review indicates 85% of enterprise IT departments mandate immutable audit logs before granting production database access.",
  },
  {
    id: "offer",
    tabLabel: "Offer",
    category: "EXECUTIVE COMPENSATION & CAREER",
    question: "Should I accept a high-equity Series A offer over an established tech role?",
    flaggedAssumption:
      "“A 1.5% equity grant at current valuation guarantees a superior 4-year outcome compared to higher cash compensation and liquid assets.”",
    followUpQuestion:
      "What is the net diluted value of the grant under a 3x liquidation preference and 40% future secondary dilution if an exit takes 7 years?",
    auditDetail:
      "Symmetrical financial accounting surfaces illiquid risk: the cash shortfall requires ₹14L personal reserves during the mandatory vesting cliff.",
  },
];

export default function EditorialLandingPage() {
  const router = useRouter();

  // User auth state
  const [user, setUser] = useState<User | null>(null);
  const [loadingUser, setLoadingUser] = useState(true);

  // Global Shared Theme State: Light (cream) or Dark (ink-navy)
  const { theme, toggleTheme } = useTheme();

  // Scroll offset for wordmark parallax
  const [scrollY, setScrollY] = useState(0);

  // Cases in action active tab
  const [activeCaseTab, setActiveCaseTab] = useState<string>("cloud");

  // 3D Pointer Tilt State for Case Card
  const [cardTilt, setCardTilt] = useState({ rx: 0, ry: 0 });
  const caseCardRef = useRef<HTMLDivElement>(null);

  // Check user authentication
  useEffect(() => {
    async function checkAuth() {
      try {
        const u = await getMe();
        setUser(u);
      } catch {
        setUser(null);
      } finally {
        setLoadingUser(false);
      }
    }
    checkAuth();
  }, []);

  // Scroll listener for hero wordmark parallax
  useEffect(() => {
    const handleScroll = () => {
      setScrollY(window.scrollY);
    };
    window.addEventListener("scroll", handleScroll, { passive: true });
    return () => window.removeEventListener("scroll", handleScroll);
  }, []);

  const CTA_ROUTE = user
    ? "/dashboard?action=new"
    : "/auth?redirect=/dashboard?action=new";

  const handlePointerMoveCard = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!caseCardRef.current) return;
    const rect = caseCardRef.current.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    const centerX = rect.width / 2;
    const centerY = rect.height / 2;

    // Max 14deg Y, 12deg X
    const ry = ((x - centerX) / centerX) * 14;
    const rx = -((y - centerY) / centerY) * 12;
    setCardTilt({ rx, ry });
  };

  const handlePointerLeaveCard = () => {
    setCardTilt({ rx: 0, ry: 0 });
  };

  const currentCase =
    CASES_DATA.find((c) => c.id === activeCaseTab) || CASES_DATA[0];

  const isScrolled = scrollY > 10;

  return (
    <div
      data-theme={theme}
      className={`min-h-screen font-courier antialiased transition-colors duration-300 ${
        theme === "dark"
          ? "dark bg-[#181614] text-[#F0EAE1] selection:bg-[#D4AA50] selection:text-[#181614]"
          : "bg-[#F4F0E6] text-[#1d1d1b] selection:bg-[#443a30] selection:text-[#F4F0E6]"
      }`}
    >
      {/* ==================================================
          FIRST SECTION: NAVIGATION (Fixed 58px)
          Fully Theme-Aware Masthead (Cream / Ink-Navy)
          ================================================== */}
      <nav
        className={`fixed top-0 left-0 right-0 h-[58px] z-40 px-6 lg:px-16 flex items-center justify-between transition-all duration-300 bg-transparent backdrop-blur-md border-b ${
          theme === "dark"
            ? "border-[#38332C] text-[#F0EAE1]"
            : "border-[#242019]/15 text-[#242019]"
        }`}
      >
        {/* Left Brand Identity: Antique Magnifying Lens Logo + Sleek Serif Wordmark */}
        <BrandLogo theme={theme} />

        {/* Right Section: Actions + Theme Shutter Dial + Extreme Right User Profile */}
        <div className="flex items-center space-x-2.5 sm:space-x-3">
          {loadingUser ? (
            <span
              className={`text-[15px] tracking-[0.08em] ${
                theme === "dark" ? "text-[#A89F91]" : "text-[#97907e]"
              }`}
            >
              VERIFYING...
            </span>
          ) : user ? (
            <div className="flex items-center">
              <Link
                href="/dashboard"
                className={`text-[15px] font-bold tracking-[0.08em] px-3.5 py-1.5 border transition-colors ${
                  theme === "dark"
                    ? "border-[#D4AA50] bg-[#D4AA50] text-[#181614] hover:bg-[#E5BE64] hover:text-[#181614]"
                    : "border-[#242019] bg-[#242019] text-[#F5F1E8] hover:bg-transparent hover:text-[#242019]"
                }`}
                title="Open active reasoning dashboard & workspaces"
              >
                DASHBOARD →
              </Link>
            </div>
          ) : (
            <div className="flex items-center space-x-2 sm:space-x-2.5">
              <Link
                href="/auth"
                className={`text-[15px] font-bold tracking-[0.08em] px-2.5 py-1 transition-colors ${
                  theme === "dark"
                    ? "text-[#A89F91] hover:text-[#D4AA50]"
                    : "text-[#596474] hover:text-[#6e655a]"
                }`}
              >
                SIGN IN
              </Link>
              <Link
                href="/auth?redirect=/dashboard?action=new"
                className={`text-[15px] font-bold tracking-[0.08em] px-3.5 py-1.5 border transition-colors ${
                  theme === "dark"
                    ? "border-[#D4AA50] bg-[#D4AA50] text-[#181614] hover:bg-[#E5BE64] hover:text-[#181614]"
                    : "border-[#242019] bg-[#242019] text-[#F5F1E8] hover:bg-transparent hover:text-[#242019]"
                }`}
              >
                CHALLENGE A DECISION
              </Link>
            </div>
          )}

          {/* Optical Aperture Shutter Dial (f/1.4 Lux <-> f/16 Nox) */}
          <div className="pl-2 sm:pl-3 border-l border-[#242019]/15 dark:border-[#38332C] flex items-center">
            <ApertureToggle theme={theme} onToggle={toggleTheme} />
          </div>

          {/* Extreme Right: User Account Profile Avatar & Badge */}
          {user && (
            <div className="pl-2 sm:pl-3 border-l border-[#242019]/15 dark:border-[#38332C] flex items-center">
              <Link
                href="/profile"
                className="group flex items-center gap-2 hover:opacity-85 transition-opacity"
                title={`Signed in as ${user.display_name || user.email} (View Profile)`}
              >
                <div className="w-7 h-7 rounded-full bg-[#26211b] dark:bg-[#D4AA50] text-[#F5F1E8] dark:text-[#181614] font-bold text-xs flex items-center justify-center uppercase shadow-2xs group-hover:scale-105 transition-transform">
                  {(user.display_name || user.email)[0]}
                </div>
                <span
                  className={`hidden sm:inline text-[15px] tracking-[0.08em] font-semibold transition-colors ${
                    theme === "dark"
                      ? "text-[#F0EAE1] group-hover:text-[#D4AA50]"
                      : "text-[#26211b] group-hover:text-[#6e655a]"
                  }`}
                >
                  {user.display_name || user.email.split("@")[0]}
                </span>
              </Link>
            </div>
          )}
        </div>
      </nav>

      {/* Authenticated User Status Bar */}
      {user && (
        <div
          className={`pt-[58px] border-b px-6 py-2 text-[15px] tracking-[0.08em] flex items-center justify-between transition-colors duration-300 ${
            theme === "dark"
              ? "bg-[#221F1C] border-[#38332C] text-[#A89F91]"
              : "bg-[#E9E3D7] border-[#242019]/15 text-[#596474]"
          }`}
        >
          <div className="flex items-center gap-2">
            <span
              className={`w-1.5 h-1.5 ${
                theme === "dark" ? "bg-[#D4AA50]" : "bg-[#6e655a]"
              }`}
            />
            <span>
              AUTHENTICATED DOSSIER WORKSPACE:{" "}
              <strong
                className={
                  theme === "dark" ? "text-[#F0EAE1]" : "text-[#242019]"
                }
              >
                {user.email}
              </strong>
              . READY FOR REASONING SCRUTINY.
            </span>
          </div>
        </div>
      )}

      {/* ==================================================
          HERO SECTION (Theme-Aware Light & Dark)
          ================================================== */}
      <section
        className={`relative flex flex-col justify-center ${
          user
            ? "min-h-[calc(96dvh-36px)] pt-10"
            : "min-h-[96dvh] pt-[58px]"
        } pb-20 sm:pb-24 px-6 sm:px-12 lg:px-20 border-b overflow-hidden transition-colors duration-300 ${
          theme === "dark"
            ? "bg-[#221F1C] border-[#38332C]"
            : "bg-[#E9E3D7] border-[#242019]/15"
        }`}
      >
        <div className="w-full max-w-4xl mx-auto relative z-10">
          {/* Kicker */}
          <div className="flex items-center gap-3 mb-6">
            <span
              className={`text-[15px] font-courier tracking-[0.1em] font-bold ${
                theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
              }`}
            >
              DECISION INTELLIGENCE / 01
            </span>
            <span
              className={`w-6 h-[1px] ${
                theme === "dark" ? "bg-[#D4AA50]/40" : "bg-[#6e655a]/40"
              }`}
            />
            <span
              className={`text-[15px] font-courier tracking-[0.08em] ${
                theme === "dark" ? "text-[#A89F91]" : "text-[#97907e]"
              }`}
            >
              REASONING SCRUTINY ENGINE
            </span>
          </div>

          {/* Headline */}
          <h1
            className={`font-newsreader text-4xl sm:text-6xl lg:text-7xl font-normal tracking-[-0.02em] leading-[1.08] mb-6 ${
              theme === "dark" ? "text-[#F0EAE1]" : "text-[#242019]"
            }`}
          >
            Don&apos;t just make the decision.{" "}
            <span
              className={`italic font-normal block sm:inline ${
                theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
              }`}
            >
              Challenge it.
            </span>
          </h1>

          {/* Supporting Copy */}
          <p
            className={`font-courier text-xs sm:text-sm leading-[1.9] max-w-2xl mb-8 ${
              theme === "dark" ? "text-[#A89F91]" : "text-[#596474]"
            }`}
          >
            DecisionLens puts your decisions under scrutiny. Explore trade-offs, test assumptions,
            uncover gaps, and see how your reasoning holds up from multiple perspectives — before you commit.
          </p>

          {/* Primary & Secondary CTAs */}
          <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-3 mb-10">
            <Link
              href={CTA_ROUTE}
              className={`px-6 py-3.5 border font-courier text-xs tracking-[0.08em] uppercase font-bold transition-colors text-center inline-block ${
                theme === "dark"
                  ? "border-[#D4AA50] bg-[#D4AA50] text-[#181614] hover:bg-[#E5BE64] hover:text-[#181614]"
                  : "border-[#242019] bg-[#242019] text-[#F5F1E8] hover:bg-transparent hover:text-[#242019]"
              }`}
            >
              Challenge a Decision →
            </Link>
            <a
              href="#the-flow"
              className={`px-6 py-3.5 border font-courier text-xs tracking-[0.08em] uppercase transition-colors text-center ${
                theme === "dark"
                  ? "border-[#38332C] bg-transparent text-[#F0EAE1] hover:border-[#D4AA50]"
                  : "border-[#242019]/30 bg-transparent text-[#242019] hover:border-[#242019]"
              }`}
            >
              See How It Works ↓
            </a>
          </div>

          {/* Process Index Strip */}
          <div
            className={`pt-6 border-t grid grid-cols-2 sm:grid-cols-6 gap-2 text-[14px] font-courier tracking-[0.08em] ${
              theme === "dark"
                ? "border-[#38332C] text-[#A89F91]"
                : "border-[#242019]/15 text-[#596474]"
            }`}
          >
            <div className="flex items-center gap-1.5">
              <span
                className={`font-bold ${
                  theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
                }`}
              >
                01
              </span>
              <span
                className={`font-bold ${
                  theme === "dark" ? "text-[#F0EAE1]" : "text-[#242019]"
                }`}
              >
                DECISION
              </span>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={
                  theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
                }
              >
                →
              </span>
              <span>ASSUMPTIONS</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={
                  theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
                }
              >
                →
              </span>
              <span>EVIDENCE</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={
                  theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
                }
              >
                →
              </span>
              <span>BIAS</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={
                  theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
                }
              >
                →
              </span>
              <span>TRADE-OFFS</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={
                  theme === "dark" ? "text-[#D4AA50]" : "text-[#6e655a]"
                }
              >
                →
              </span>
              <span>RISKS</span>
            </div>
          </div>
        </div>

        {/* Oversized Faded DECISION Wordmark */}
        <div
          className="absolute -bottom-8 left-0 right-0 pointer-events-none select-none overflow-hidden opacity-[0.04] transition-transform duration-100 ease-out"
          style={{
            transform: `translateY(${Math.min(scrollY * 0.08, 30)}px) scale(${1 + Math.min(scrollY * 0.0003, 0.05)})`,
          }}
        >
          <svg
            viewBox="0 0 1000 150"
            className="block w-full h-auto"
            preserveAspectRatio="xMidYMax meet"
            aria-hidden="true"
          >
            <text
              x="500"
              y="148"
              textAnchor="middle"
              textLength="990"
              lengthAdjust="spacingAndGlyphs"
              className="font-newsreader font-bold"
              fontSize="150"
              style={{ fill: theme === "dark" ? "#F0EAE1" : "#26211b" }}
            >
              DECISION
            </text>
          </svg>
        </div>
      </section>

      {/* ==================================================
          TORN-PAPER ZIGZAG DIVIDER (Between Hero & Flow)
          ================================================== */}
      <div
        className="w-full h-4 overflow-hidden select-none pointer-events-none -mt-2 relative z-20"
        style={{
          backgroundColor: theme === "dark" ? "#181614" : "#EDE7D6",
          clipPath:
            "polygon(0% 0%, 2% 100%, 4% 0%, 6% 100%, 8% 0%, 10% 100%, 12% 0%, 14% 100%, 16% 0%, 18% 100%, 20% 0%, 22% 100%, 24% 0%, 26% 100%, 28% 0%, 30% 100%, 32% 0%, 34% 100%, 36% 0%, 38% 100%, 40% 0%, 42% 100%, 44% 0%, 46% 100%, 48% 0%, 50% 100%, 52% 0%, 54% 100%, 56% 0%, 58% 100%, 60% 0%, 62% 100%, 64% 0%, 66% 100%, 68% 0%, 70% 100%, 72% 0%, 74% 100%, 76% 0%, 78% 100%, 80% 0%, 82% 100%, 84% 0%, 86% 100%, 88% 0%, 90% 100%, 92% 0%, 94% 100%, 96% 0%, 98% 100%, 100% 0%, 100% 100%, 0% 100%)",
        }}
      />

      {/* ==================================================
          DECONSTRUCTION CANVAS
          (Pinned ~260vh tall with sticky 100vh 3D Three.js stage)
          ================================================== */}
      <section id="the-flow" className="relative">
        <TornDecisionCanvas
          theme={theme}
          onChallengeClick={() => router.push(CTA_ROUTE)}
        />
      </section>

      {/* ==================================================
          CASES IN ACTION
          ================================================== */}
      <section
        id="cases-in-action"
        className={`py-20 sm:py-28 px-4 sm:px-8 lg:px-16 border-b transition-colors duration-300 ${
          theme === "dark"
            ? "bg-[#181614] border-[#38332C]"
            : "bg-[#F4F0E6] border-[#cfc7b2]"
        }`}
      >
        <div className="max-w-4xl mx-auto">
          {/* Section Kicker */}
          <div className="mb-8">
            <span
              className={`text-xs font-courier tracking-[0.14em] uppercase font-bold block mb-2 ${
                theme === "dark" ? "text-[#D4AA50]" : "text-[#443a30]"
              }`}
            >
              CASES IN ACTION
            </span>
            <h2
              className={`font-newsreader text-3xl sm:text-5xl font-normal leading-tight ${
                theme === "dark" ? "text-[#F0EAE1]" : "text-[#1d1d1b]"
              }`}
            >
              Assumptions, exposed before commitment.
            </h2>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-12 gap-8 items-start">
            {/* Left Column: Question & Tabs (5 Cols) */}
            <div className="lg:col-span-5 space-y-6">
              {/* Category Pill */}
              <span
                className={`text-[15px] font-bold tracking-wider uppercase px-2.5 py-1 rounded border font-courier ${
                  theme === "dark"
                    ? "bg-[#221F1C] text-[#D4AA50] border-[#38332C]"
                    : "bg-[#EDE7D6] text-[#443a30] border-[#cfc7b2]"
                }`}
              >
                {currentCase.category}
              </span>

              {/* Central Question */}
              <h3
                className={`font-newsreader text-2xl sm:text-3xl font-normal leading-snug ${
                  theme === "dark" ? "text-[#F0EAE1]" : "text-[#1d1d1b]"
                }`}
              >
                “{currentCase.question}”
              </h3>

              {/* Tabs (Cloud, Hire, Launch, Offer) */}
              <div
                className={`p-1.5 border rounded-sm grid grid-cols-4 gap-1 font-courier text-xs ${
                  theme === "dark"
                    ? "bg-[#221F1C] border-[#38332C]"
                    : "bg-[#EDE7D6] border-[#cfc7b2]"
                }`}
              >
                {CASES_DATA.map((c) => {
                  const isActive = activeCaseTab === c.id;
                  return (
                    <button
                      key={c.id}
                      type="button"
                      onClick={() => setActiveCaseTab(c.id)}
                      className={`py-2 px-1 text-center font-bold tracking-wider transition-all cursor-pointer ${
                        isActive
                          ? theme === "dark"
                            ? "bg-[#D4AA50] text-[#181614] shadow-sm"
                            : "bg-[#1d1d1b] text-[#F4F0E6] shadow-sm"
                          : theme === "dark"
                            ? "text-[#A89F91] hover:text-[#F0EAE1]"
                            : "text-[#4f4b40] hover:text-[#1d1d1b]"
                      }`}
                    >
                      {c.tabLabel}
                    </button>
                  );
                })}
              </div>

              {/* Analytical Telemetry Note */}
              <p
                className={`text-xs sm:text-sm font-courier leading-relaxed ${
                  theme === "dark" ? "text-[#A89F91]" : "text-[#4f4b40]"
                }`}
              >
                {currentCase.auditDetail}
              </p>

              {/* Action Button */}
              <Link
                href={CTA_ROUTE}
                className={`inline-block text-xs font-bold font-courier uppercase tracking-wider py-2.5 px-4 border transition ${
                  theme === "dark"
                    ? "bg-[#D4AA50] text-[#181614] border-[#D4AA50] hover:bg-[#E5BE64] hover:text-[#181614]"
                    : "bg-[#242019] text-[#F4F0E6] border-[#242019] hover:bg-transparent hover:text-[#242019]"
                }`}
              >
                Challenge This Archetype →
              </Link>
            </div>

            {/* Right Column: "Assumption Flagged" Card with Amber Border & 3D Tilt (7 Cols) */}
            <div
              className="lg:col-span-7"
              style={{ perspective: "1000px" }}
              onPointerMove={handlePointerMoveCard}
              onPointerLeave={handlePointerLeaveCard}
            >
              <motion.div
                ref={caseCardRef}
                initial={{ opacity: 0, y: 24 }}
                whileInView={{ opacity: 1, y: 0 }}
                viewport={{ once: true, margin: "-80px" }}
                transition={{ duration: 0.6, ease: [0.16, 1, 0.3, 1] }}
                className={`p-6 sm:p-8 border border-l-4 transition-all shadow-md font-courier space-y-5 ${
                  theme === "dark"
                    ? "bg-[#221F1C] border-[#38332C] border-l-[#D4AA50] text-[#F0EAE1]"
                    : "bg-[#EDE7D6] border-[#cfc7b2] border-l-[#7a4e10] text-[#1d1d1b]"
                }`}
                style={{
                  transform: `rotateX(${cardTilt.rx}deg) rotateY(${cardTilt.ry}deg)`,
                  transformStyle: "preserve-3d",
                  clipPath:
                    "polygon(0% 0%, 98% 1.5%, 100% 98.5%, 1.5% 100%)",
                }}
              >
                {/* Header Stamp */}
                <div className="flex items-center justify-between pb-3 border-current/15 border-b">
                  <div className="flex items-center gap-2">
                    <span
                      className={`w-2.5 h-2.5 rounded-full ${
                        theme === "dark" ? "bg-[#D4AA50]" : "bg-[#7a4e10]"
                      } animate-pulse`}
                    />
                    <span
                      className={`text-xs font-bold uppercase tracking-wider ${
                        theme === "dark" ? "text-[#D4AA50]" : "text-[#7a4e10]"
                      }`}
                    >
                      ASSUMPTION FLAGGED
                    </span>
                  </div>
                </div>

                {/* Flagged Assumption Quote with translateZ depth */}
                <div style={{ transform: "translateZ(20px)" }}>
                  <p className="font-newsreader text-xl sm:text-2xl font-normal leading-relaxed italic">
                    {currentCase.flaggedAssumption}
                  </p>
                </div>

                {/* Challenging Follow-up Question */}
                <div
                  className={`p-4 border text-xs sm:text-sm space-y-1.5 ${
                    theme === "dark"
                      ? "bg-[#181614]/80 border-[#38332C] text-[#D4AA50]"
                      : "bg-[#F4F0E6] border-[#cfc7b2] text-[#443a30]"
                  }`}
                  style={{ transform: "translateZ(12px)" }}
                >
                  <span className="font-bold text-[15px] uppercase tracking-wider block opacity-90">
                    THE CHALLENGING QUESTION:
                  </span>
                  <p className="italic font-newsreader text-base sm:text-lg leading-snug">
                    “{currentCase.followUpQuestion}”
                  </p>
                </div>

                {/* Footer Note */}
                <div className="text-[15px] opacity-75 pt-2 flex items-center justify-between">
                  <span>Audited via DecisionLens Cognitive Structuring</span>
                  <span>Fault Category: {currentCase.category.split(" ")[0]}</span>
                </div>
              </motion.div>
            </div>
          </div>
        </div>
      </section>

      {/* ==================================================
          TORN-PAPER ZIGZAG DIVIDER (Above Philosophy Band)
          ================================================== */}
      <div
        className="w-full h-4 overflow-hidden select-none pointer-events-none -mt-2 relative z-20"
        style={{
          backgroundColor: theme === "dark" ? "#181614" : "#EDE7D6",
          clipPath:
            "polygon(0% 0%, 2% 100%, 4% 0%, 6% 100%, 8% 0%, 10% 100%, 12% 0%, 14% 100%, 16% 0%, 18% 100%, 20% 0%, 22% 100%, 24% 0%, 26% 100%, 28% 0%, 30% 100%, 32% 0%, 34% 100%, 36% 0%, 38% 100%, 40% 0%, 42% 100%, 44% 0%, 46% 100%, 48% 0%, 50% 100%, 52% 0%, 54% 100%, 56% 0%, 58% 100%, 60% 0%, 62% 100%, 64% 0%, 66% 100%, 68% 0%, 70% 100%, 72% 0%, 74% 100%, 76% 0%, 78% 100%, 80% 0%, 82% 100%, 84% 0%, 86% 100%, 88% 0%, 90% 100%, 92% 0%, 94% 100%, 96% 0%, 98% 100%, 100% 0%, 100% 100%, 0% 100%)",
        }}
      />

      {/* ==================================================
          CLOSING STATEMENT, ARCHIVAL SEAL & FOOTER
          (Merged non-repetitive finale + WCAG-safe footer)
          ================================================== */}
      <section
        id="philosophy"
        className={`pt-20 sm:pt-28 pb-12 sm:pb-16 px-6 sm:px-12 lg:px-20 transition-colors duration-300 relative ${
          theme === "dark"
            ? "bg-[#221F1C] text-[#F0EAE1]"
            : "bg-[#EDE7D6] text-[#1d1d1b]"
        }`}
      >
        <motion.div
          initial={{ opacity: 0, y: 24 }}
          whileInView={{ opacity: 1, y: 0 }}
          viewport={{ once: true, margin: "-60px" }}
          transition={{ duration: 0.7, ease: [0.16, 1, 0.3, 1] }}
          className="max-w-5xl mx-auto"
        >
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-12 lg:gap-10 items-center pb-16 sm:pb-20">
            {/* Left (8 Cols): Monograph Pull-Quote */}
            <div className="lg:col-span-8 space-y-5">
              <div className="flex items-center gap-3">
                <span
                  className={`w-10 h-[1.5px] ${
                    theme === "dark" ? "bg-[#D4AA50]" : "bg-[#75581F]"
                  }`}
                />
                <span
                  className={`text-xs font-courier tracking-[0.16em] uppercase font-bold ${
                    theme === "dark" ? "text-[#D4AA50]" : "text-[#75581F]"
                  }`}
                >
                  EPISTEMIC RIGOR · NOTE FINALE
                </span>
              </div>

              <h2
                className={`font-newsreader text-4xl sm:text-5xl lg:text-[56px] font-normal leading-[1.08] tracking-[-0.015em] ${
                  theme === "dark" ? "text-[#F0EAE1]" : "text-[#1d1d1b]"
                }`}
              >
                DecisionLens doesn&apos;t choose for&nbsp;you.
                <span
                  className={`block italic font-normal mt-1.5 ${
                    theme === "dark" ? "text-[#D4AA50]" : "text-[#75581F]"
                  }`}
                >
                  It makes the reasoning harder to ignore.
                </span>
              </h2>

              <p
                className={`font-courier text-sm sm:text-base max-w-xl leading-relaxed pt-1 ${
                  theme === "dark" ? "text-[#B5AC9D]" : "text-[#4A433B]"
                }`}
              >
                Before committing engineering cycles, capital, or strategy — see your reasoning on paper.
              </p>
            </div>

            {/* Right (4 Cols): Verified Archive Seal & Stacked CTA */}
            <div className="lg:col-span-4 flex flex-col items-start lg:items-center space-y-6">
              {/* Geometric Brass Owl Archive Seal */}
              <div
                className="select-none pointer-events-none"
                aria-hidden="true"
              >
                <svg
                  width="126"
                  height="126"
                  viewBox="0 0 140 140"
                  fill="none"
                  xmlns="http://www.w3.org/2000/svg"
                  className={theme === "dark" ? "text-[#D4AA50]" : "text-[#75581F]"}
                >
                  <circle cx="70" cy="70" r="64" stroke="currentColor" strokeWidth="1.5" />
                  <circle cx="70" cy="70" r="56" stroke="currentColor" strokeWidth="0.9" strokeOpacity="0.65" />
                  <circle cx="70" cy="70" r="38" stroke="currentColor" strokeWidth="1.1" strokeOpacity="0.85" />

                  <defs>
                    <path id="sealTopArc" d="M 22,70 A 48,48 0 0,1 118,70" />
                    <path id="sealBottomArc" d="M 18,72 A 52,52 0 0,0 122,72" />
                  </defs>

                  <text
                    fill="currentColor"
                    fontSize="9.5"
                    fontFamily="Courier Prime, monospace"
                    fontWeight="700"
                    letterSpacing="2.4"
                  >
                    <textPath href="#sealTopArc" startOffset="50%" textAnchor="middle">
                      DECISIONLENS
                    </textPath>
                  </text>
                  <text
                    fill="currentColor"
                    fontSize="8.5"
                    fontFamily="Courier Prime, monospace"
                    fontWeight="700"
                    letterSpacing="1.8"
                  >
                    <textPath href="#sealBottomArc" startOffset="50%" textAnchor="middle">
                      VERIFIED ARCHIVE
                    </textPath>
                  </text>

                  {/* Minimal Owl Monogram */}
                  <rect x="52" y="51" width="36" height="38" rx="4" stroke="currentColor" strokeWidth="1.4" />
                  <path d="M52 54 L63 63 M88 54 L77 63" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
                  <circle cx="62" cy="67" r="4.5" stroke="currentColor" strokeWidth="1.3" />
                  <circle cx="78" cy="67" r="4.5" stroke="currentColor" strokeWidth="1.3" />
                  <circle cx="62" cy="67" r="1.4" fill="currentColor" />
                  <circle cx="78" cy="67" r="1.4" fill="currentColor" />
                  <path d="M67 74 L70 79 L73 74 Z" stroke="currentColor" strokeWidth="1.2" fill="none" />
                  <path d="M56 89 L64 81 M84 89 L76 81" stroke="currentColor" strokeWidth="1.1" strokeOpacity="0.7" />
                </svg>
              </div>

              <div className="flex flex-col items-start lg:items-center gap-3 w-full sm:w-auto">
                <Link
                  href={CTA_ROUTE}
                  className={`w-full sm:w-auto px-7 py-3.5 border font-courier text-xs tracking-[0.08em] uppercase font-bold transition-colors text-center inline-block whitespace-nowrap ${
                    theme === "dark"
                      ? "border-[#D4AA50] bg-[#D4AA50] text-[#181614] hover:bg-[#E5BE64] hover:text-[#181614]"
                      : "border-[#1d1d1b] bg-[#1d1d1b] text-[#FAF6EC] hover:bg-transparent hover:text-[#1d1d1b]"
                  }`}
                >
                  Challenge a Decision →
                </Link>
                <Link
                  href="/portfolio"
                  className={`font-courier text-xs font-semibold underline underline-offset-4 transition-colors ${
                    theme === "dark"
                      ? "text-[#B5AC9D] hover:text-[#D4AA50]"
                      : "text-[#4A433B] hover:text-[#1d1d1b]"
                  }`}
                >
                  View Decision Portfolio →
                </Link>
              </div>
            </div>
          </div>

          {/* Minimal Hairline Footer */}
          <footer
            className={`pt-8 border-t flex flex-col sm:flex-row items-center justify-between text-[13px] font-courier gap-4 ${
              theme === "dark"
                ? "border-[#38332C] text-[#B5AC9D]"
                : "border-[#242019]/20 text-[#524B42]"
            }`}
          >
            <div className="font-courier tracking-[0.12em] uppercase">
              <span>EPISTEMIC REASONING &amp; DECISION SCRUTINY ARCHIVE</span>
            </div>

            <div className="flex items-center gap-5">
              <Link
                href="/portfolio"
                className={`transition-colors font-medium ${
                  theme === "dark"
                    ? "hover:text-[#F0EAE1]"
                    : "hover:text-[#1d1d1b]"
                }`}
              >
                Portfolio
              </Link>
              <Link
                href="/dashboard"
                className={`font-bold hover:underline ${
                  theme === "dark" ? "text-[#D4AA50]" : "text-[#1d1d1b]"
                }`}
              >
                DASHBOARD →
              </Link>
            </div>
          </footer>
        </motion.div>
      </section>
    </div>
  );
}
