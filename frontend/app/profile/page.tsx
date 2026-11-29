"use client";

import React, { useState, useEffect, useCallback, useMemo } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import AppShell from "@/components/AppShell";
import { formatDisplayName } from "@/components/Sidebar";
import { useTheme } from "@/context/ThemeContext";
import {
  getMe,
  updateProfile,
  getFolders,
  getDecisions,
  changePassword,
  clearStoredToken,
  User,
  Folder,
  Decision,
} from "@/lib/api";
import {
  LogOut,
  Sun,
  Moon,
  Download,
  Check,
  ChevronDown,
  ChevronUp,
  AlertCircle,
  CheckCircle2,
  Eye,
  EyeOff,
  ArrowRight,
  Lock,
  Key,
  Pencil,
  ShieldCheck,
  Database,
  Folder as FolderIcon,
  X,
} from "lucide-react";

type ProfileTab = "activity" | "security";

export default function ProfilePage() {
  const router = useRouter();
  const { theme, setTheme } = useTheme();

  // User & Workspace Data
  const [currentUser, setCurrentUser] = useState<User | null>(null);
  const [folders, setFolders] = useState<Folder[]>([]);
  const [decisions, setDecisions] = useState<Decision[]>([]);
  const [loading, setLoading] = useState(true);

  // Active Right-Column Tab
  const [activeTab, setActiveTab] = useState<ProfileTab>("activity");

  // Inline Edit Display Name State
  const [isEditingName, setIsEditingName] = useState(false);
  const [draftName, setDraftName] = useState("");
  const [savingName, setSavingName] = useState(false);
  const [nameError, setNameError] = useState<string | null>(null);
  const [nameSavedBanner, setNameSavedBanner] = useState(false);

  // Security / Change Password Accordion State
  const [showPasswordSection, setShowPasswordSection] = useState(false);
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPasswordText, setShowPasswordText] = useState(false);
  const [passwordLoading, setPasswordLoading] = useState(false);
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [passwordSuccess, setPasswordSuccess] = useState<string | null>(null);

  // Export State
  const [exportingData, setExportingData] = useState(false);

  // Load User & Deliberations
  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const user = await getMe();
      setCurrentUser(user);
      if (user) {
        setDraftName(formatDisplayName(user.display_name, user.email));
        const [folderList, decisionList] = await Promise.all([
          getFolders().catch(() => []),
          getDecisions().catch(() => []),
        ]);
        setFolders(folderList);
        setDecisions(decisionList);
      }
    } catch {
      setCurrentUser(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Derived Telemetry
  const decidedCount = useMemo(
    () => decisions.filter((d) => d.status === "decided").length,
    [decisions]
  );
  const consensusRate = useMemo(() => {
    if (decisions.length === 0) return 0;
    return Math.round((decidedCount / decisions.length) * 100);
  }, [decisions, decidedCount]);

  const resolvedDisplayName = currentUser
    ? formatDisplayName(currentUser.display_name, currentUser.email)
    : "User";

  const avatarInitial = resolvedDisplayName.charAt(0).toUpperCase() || "U";

  const joinedDate = currentUser?.created_at
    ? new Date(currentUser.created_at).toLocaleDateString("en-US", {
        month: "short",
        year: "numeric",
      })
    : "Active";

  const handleStartEditName = () => {
    setNameError(null);
    setDraftName(resolvedDisplayName);
    setIsEditingName(true);
  };

  const handleCancelEditName = () => {
    setIsEditingName(false);
    setNameError(null);
    setDraftName(resolvedDisplayName);
  };

  const handleSaveName = async (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    const cleaned = draftName.trim();
    if (!cleaned) {
      setNameError("Display name cannot be empty.");
      return;
    }
    if (cleaned.length > 150) {
      setNameError("Display name must be 150 characters or fewer.");
      return;
    }
    setSavingName(true);
    setNameError(null);
    try {
      const updated = await updateProfile({ display_name: cleaned });
      setCurrentUser(updated);
      setIsEditingName(false);
      setNameSavedBanner(true);
      if (typeof window !== "undefined") {
        window.dispatchEvent(new Event("dl:profile-updated"));
      }
      setTimeout(() => setNameSavedBanner(false), 2600);
    } catch (err: unknown) {
      setNameError(err instanceof Error ? err.message : "Unable to update display name.");
    } finally {
      setSavingName(false);
    }
  };

  // Password Change
  const isPasswordValid = newPassword.length >= 8 && newPassword === confirmPassword;

  const handlePasswordSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setPasswordError(null);
    setPasswordSuccess(null);

    if (!currentPassword) {
      setPasswordError("Please enter your current password.");
      return;
    }
    if (newPassword.length < 8) {
      setPasswordError("New password must be at least 8 characters.");
      return;
    }
    if (newPassword !== confirmPassword) {
      setPasswordError("Passwords do not match.");
      return;
    }

    setPasswordLoading(true);
    try {
      const res = await changePassword(currentPassword, newPassword);
      setPasswordSuccess(res.message || "Password updated successfully.");
      setCurrentPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setTimeout(() => setShowPasswordSection(false), 2000);
    } catch (err: unknown) {
      setPasswordError(
        err instanceof Error
          ? err.message
          : "Failed to change password. Please verify current credentials."
      );
    } finally {
      setPasswordLoading(false);
    }
  };

  const handleLogout = () => {
    clearStoredToken();
    router.push("/auth");
  };

  // Export JSON Archive
  const handleExportArchive = () => {
    if (!currentUser) return;
    setExportingData(true);
    try {
      const exportPayload = {
        meta: {
          system: "DecisionLens",
          exported_at: new Date().toISOString(),
          version: "2.4.0",
        },
        profile: {
          id: currentUser.id,
          email: currentUser.email,
          display_name: currentUser.display_name || null,
          joined_at: currentUser.created_at,
          auth_method: currentUser.oauth_provider || "password",
        },
        workspaces: folders.map((f) => ({
          id: f.id,
          name: f.name,
          description: f.description || "",
          created_at: f.created_at,
        })),
        decisions: decisions.map((d) => ({
          id: d.id,
          title: d.title,
          folder_id: d.folder_id,
          status: d.status,
          record_type: d.record_type,
          domain: d.domain,
          created_at: d.created_at,
        })),
      };

      const blob = new Blob([JSON.stringify(exportPayload, null, 2)], {
        type: "application/json;charset=utf-8",
      });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      const slug = currentUser.email.split("@")[0] || "executive";
      link.href = url;
      link.download = `decisionlens_dossier_${slug}_${new Date().toISOString().split("T")[0]}.json`;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);
    } finally {
      setExportingData(false);
    }
  };

  return (
    <AppShell onRefresh={loadData} maxWidthClass="max-w-[1040px]">
      {loading ? (
        <div className="space-y-6 py-8 animate-pulse">
          <div className="h-12 w-64 bg-[#EDE5D5] dark:bg-[#221F1C] rounded-lg border border-[#CFC7B2] dark:border-[#38332C]" />
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
            <div className="lg:col-span-4 h-72 bg-[#FAF6EC] dark:bg-[#221F1C] rounded-xl border border-[#CFC7B2] dark:border-[#38332C]" />
            <div className="lg:col-span-8 h-80 bg-[#FAF6EC] dark:bg-[#221F1C] rounded-xl border border-[#CFC7B2] dark:border-[#38332C]" />
          </div>
        </div>
      ) : !currentUser ? (
        <div className="bg-[#FAF6EC] dark:bg-[#221F1C] rounded-xl p-10 text-center max-w-md mx-auto my-20 border border-[#CFC7B2] dark:border-[#38332C] shadow-xs space-y-4">
          <div className="w-12 h-12 mx-auto rounded-full bg-[#EDE5D5] dark:bg-[#181614] border border-[#CFC7B2] dark:border-[#38332C] text-[#75581F] dark:text-[#D4AA50] flex items-center justify-center">
            <Lock className="w-5 h-5" />
          </div>
          <h1 className="text-2xl font-newsreader font-medium text-[#26211B] dark:text-[#F0EAE1]">
            Profile &amp; Settings
          </h1>
          <p className="text-sm text-[#524B42] dark:text-[#B5AC9D] leading-relaxed">
            Sign in to manage your display name, workspace defaults, and archived decision records.
          </p>
          <Link
            href="/auth"
            className="inline-flex items-center gap-2 px-5 py-2.5 bg-[#181614] dark:bg-[#D4AA50] text-[#FAF6EC] dark:text-[#181614] text-sm font-semibold rounded-lg transition hover:opacity-90"
          >
            <span>Sign In to Workspace</span>
            <ArrowRight className="w-4 h-4" />
          </Link>
        </div>
      ) : (
        <div className="font-sans space-y-7 py-4 pb-16">
          {/* Top Header Bar */}
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 pb-4 border-b border-[#CFC7B2] dark:border-[#38332C]">
            <h1 className="font-newsreader text-3xl sm:text-[34px] font-medium tracking-tight text-[#26211B] dark:text-[#F0EAE1]">
              Profile &amp; Settings
            </h1>

            <div className="flex items-center gap-3 self-start sm:self-auto">
              {/* Theme Switcher */}
              <div
                role="group"
                aria-label="Theme selection"
                className="inline-flex rounded-full border border-[#CFC7B2] dark:border-[#38332C] bg-[#E5DEC9] dark:bg-[#1C1917] p-1"
              >
                <button
                  type="button"
                  onClick={() => setTheme("light")}
                  className={`px-3 py-1.5 text-xs rounded-full transition inline-flex items-center gap-1.5 cursor-pointer ${
                    theme === "light"
                      ? "bg-[#FAF6EC] text-[#26211B] font-semibold shadow-2xs"
                      : "text-[#524B42] dark:text-[#B5AC9D] hover:text-[#26211B] dark:hover:text-[#F0EAE1]"
                  }`}
                >
                  <Sun className="w-3.5 h-3.5 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                  <span>Parchment</span>
                </button>
                <button
                  type="button"
                  onClick={() => setTheme("dark")}
                  className={`px-3 py-1.5 text-xs rounded-full transition inline-flex items-center gap-1.5 cursor-pointer ${
                    theme === "dark"
                      ? "bg-[#221F1C] text-[#F0EAE1] font-semibold shadow-2xs border border-[#38332C]"
                      : "text-[#524B42] dark:text-[#B5AC9D] hover:text-[#26211B] dark:hover:text-[#F0EAE1]"
                  }`}
                >
                  <Moon className="w-3.5 h-3.5 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                  <span>Obsidian</span>
                </button>
              </div>

              {/* Sign Out */}
              <button
                type="button"
                onClick={handleLogout}
                className="px-3.5 py-2 border border-[#CFC7B2] dark:border-[#38332C] bg-[#FAF6EC] dark:bg-[#221F1C] hover:border-rose-500/50 text-[#26211B] dark:text-[#F0EAE1] hover:text-rose-700 dark:hover:text-rose-400 text-xs font-semibold rounded-lg transition inline-flex items-center gap-1.5 cursor-pointer whitespace-nowrap"
              >
                <LogOut className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Sign Out</span>
              </button>
            </div>
          </div>

          {/* 2-Column Archival Executive Dossier Split */}
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
            {/* LEFT COLUMN (4 cols): Compact Identity Dossier Card */}
            <aside className="lg:col-span-4 rounded-xl bg-[#FAF6EC] dark:bg-[#221F1C] border border-[#CFC7B2] dark:border-[#38332C] border-t-2 border-t-[#8F6E2A] dark:border-t-[#D4AA50] p-6 shadow-xs space-y-5">
              <div className="flex items-start gap-4">
                {/* Circular Monogram Seal */}
                <div className="w-16 h-16 rounded-full bg-[#F2ECE0] dark:bg-[#181614] border-2 border-[#8F6E2A]/60 dark:border-[#D4AA50]/60 flex items-center justify-center shrink-0">
                  <span className="font-newsreader text-2xl font-semibold text-[#26211B] dark:text-[#F0EAE1]">
                    {avatarInitial}
                  </span>
                </div>

                {/* Display Name + Edit Name Toggle */}
                <div className="min-w-0 flex-1 space-y-1">
                  {!isEditingName ? (
                    <>
                      <div className="flex items-center gap-2 flex-wrap">
                        <h2 className="font-newsreader text-2xl font-medium text-[#26211B] dark:text-[#F0EAE1] leading-tight break-words">
                          {resolvedDisplayName}
                        </h2>
                        <button
                          type="button"
                          onClick={handleStartEditName}
                          className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-semibold rounded-md border border-[#CFC7B2] dark:border-[#38332C] bg-[#F2ECE0] dark:bg-[#181614] text-[#26211B] dark:text-[#F0EAE1] hover:border-[#75581F] dark:hover:border-[#D4AA50] transition cursor-pointer shrink-0"
                          aria-label="Edit display name"
                        >
                          <Pencil className="w-3 h-3 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                          <span>Edit Name</span>
                        </button>
                      </div>
                      <p className="text-xs text-[#524B42] dark:text-[#B5AC9D] leading-snug">
                        Shown across shared workspaces &amp; memos
                      </p>
                      {nameSavedBanner && (
                        <p className="text-xs font-semibold text-[#0F9D68] dark:text-emerald-400 flex items-center gap-1 pt-0.5">
                          <Check className="w-3.5 h-3.5" />
                          <span>Display name updated</span>
                        </p>
                      )}
                    </>
                  ) : (
                    <form onSubmit={handleSaveName} className="space-y-2">
                      <label htmlFor="profile-display-name" className="sr-only">
                        Display Name
                      </label>
                      <input
                        id="profile-display-name"
                        type="text"
                        autoFocus
                        maxLength={150}
                        value={draftName}
                        onChange={(e) => setDraftName(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Escape") handleCancelEditName();
                        }}
                        placeholder="Enter your name"
                        className="w-full px-3 py-1.5 text-sm bg-white dark:bg-[#181614] border border-[#8F6E2A] dark:border-[#D4AA50] rounded-lg text-[#26211B] dark:text-[#F0EAE1] focus:outline-none"
                      />
                      {nameError && (
                        <p className="text-xs text-rose-700 dark:text-rose-400">{nameError}</p>
                      )}
                      <div className="flex items-center gap-2">
                        <button
                          type="submit"
                          disabled={savingName}
                          className="px-3 py-1 text-xs font-semibold rounded-md bg-[#181614] dark:bg-[#D4AA50] text-[#FAF6EC] dark:text-[#181614] hover:opacity-90 disabled:opacity-50 cursor-pointer"
                        >
                          {savingName ? "Saving..." : "Save"}
                        </button>
                        <button
                          type="button"
                          onClick={handleCancelEditName}
                          disabled={savingName}
                          className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-medium rounded-md border border-[#CFC7B2] dark:border-[#38332C] text-[#524B42] dark:text-[#B5AC9D] hover:text-[#26211B] dark:hover:text-[#F0EAE1] cursor-pointer"
                        >
                          <X className="w-3 h-3" />
                          Cancel
                        </button>
                      </div>
                    </form>
                  )}
                </div>
              </div>

              {/* Email & Auth Method */}
              <div className="space-y-3">
                <p className="font-mono text-sm text-[#26211B] dark:text-[#F0EAE1] break-all">
                  {currentUser.email}
                </p>

                <div className="flex items-center justify-between gap-2 flex-wrap">
                  {currentUser.oauth_provider === "google" ? (
                    <span className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full border border-[#8F6E2A]/45 dark:border-[#D4AA50]/45 bg-[#F2ECE0] dark:bg-[#181614] text-xs font-semibold text-[#75581F] dark:text-[#D4AA50]">
                      <CheckCircle2 className="w-3.5 h-3.5" aria-hidden="true" />
                      <span>Google Workspace Verified</span>
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full border border-[#CFC7B2] dark:border-[#38332C] bg-[#F2ECE0] dark:bg-[#181614] text-xs font-semibold text-[#26211B] dark:text-[#F0EAE1]">
                      <Key className="w-3.5 h-3.5 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                      <span>Password Authentication</span>
                    </span>
                  )}

                  <span className="text-xs text-[#524B42] dark:text-[#B5AC9D]">
                    Member since {joinedDate}
                  </span>
                </div>
              </div>

              {/* Quiet 3-Stat Strip */}
              <div className="pt-4 border-t border-[#CFC7B2] dark:border-[#38332C] grid grid-cols-3 text-center divide-x divide-[#CFC7B2] dark:divide-[#38332C]">
                <div className="px-1">
                  <div className="font-newsreader text-2xl font-semibold text-[#26211B] dark:text-[#F0EAE1] tabular-nums">
                    {folders.length}
                  </div>
                  <div className="text-xs text-[#524B42] dark:text-[#B5AC9D]">Workspaces</div>
                </div>
                <div className="px-1">
                  <div className="font-newsreader text-2xl font-semibold text-[#26211B] dark:text-[#F0EAE1] tabular-nums">
                    {decisions.length}
                  </div>
                  <div className="text-xs text-[#524B42] dark:text-[#B5AC9D]">Decisions</div>
                </div>
                <div className="px-1">
                  <div className="font-newsreader text-2xl font-semibold text-[#26211B] dark:text-[#F0EAE1] tabular-nums">
                    {consensusRate}%
                  </div>
                  <div className="text-xs text-[#524B42] dark:text-[#B5AC9D]">Locked</div>
                </div>
              </div>
            </aside>

            {/* RIGHT COLUMN (8 cols): Tabbed Workspace Controls */}
            <div className="lg:col-span-8 space-y-4">
              {/* Pill Tab Switcher */}
              <div
                role="tablist"
                aria-label="Profile sections"
                className="grid grid-cols-2 p-1 rounded-full bg-[#E5DEC9] dark:bg-[#1C1917] border border-[#CFC7B2] dark:border-[#38332C]"
              >
                <button
                  role="tab"
                  type="button"
                  aria-selected={activeTab === "activity"}
                  onClick={() => setActiveTab("activity")}
                  className={`py-2 px-3 rounded-full text-xs sm:text-sm transition cursor-pointer ${
                    activeTab === "activity"
                      ? "bg-[#181614] dark:bg-[#D4AA50] text-[#FAF6EC] dark:text-[#181614] font-semibold shadow-2xs"
                      : "text-[#4A433B] dark:text-[#B5AC9D] hover:text-[#26211B] dark:hover:text-[#F0EAE1] font-medium"
                  }`}
                >
                  Recent Activity
                </button>
                <button
                  role="tab"
                  type="button"
                  aria-selected={activeTab === "security"}
                  onClick={() => setActiveTab("security")}
                  className={`py-2 px-3 rounded-full text-xs sm:text-sm transition cursor-pointer ${
                    activeTab === "security"
                      ? "bg-[#181614] dark:bg-[#D4AA50] text-[#FAF6EC] dark:text-[#181614] font-semibold shadow-2xs"
                      : "text-[#4A433B] dark:text-[#B5AC9D] hover:text-[#26211B] dark:hover:text-[#F0EAE1] font-medium"
                  }`}
                >
                  Security &amp; Export
                </button>
              </div>

              {/* Tab Content Surface */}
              <div className="rounded-xl bg-[#FAF6EC] dark:bg-[#221F1C] border border-[#CFC7B2] dark:border-[#38332C] p-6 sm:p-7 shadow-xs">
                {/* TAB 1: WORKSPACES & RECENT ACTIVITY */}
                {activeTab === "activity" && (
                  <div className="space-y-6">
                    {folders.length > 0 && (
                      <div className="space-y-2.5 pb-4 border-b border-[#CFC7B2] dark:border-[#38332C]">
                        <span className="font-mono text-[11px] font-bold uppercase tracking-wider text-[#75581F] dark:text-[#D4AA50] block">
                          Workspaces ({folders.length})
                        </span>
                        <div className="flex flex-wrap gap-2">
                          {folders.map((f) => (
                            <Link
                              key={f.id}
                              href={`/folders/${f.id}`}
                              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-[#CFC7B2] dark:border-[#38332C] bg-[#F2ECE0] dark:bg-[#181614] hover:border-[#8F6E2A] dark:hover:border-[#D4AA50] text-xs font-medium text-[#26211B] dark:text-[#F0EAE1] transition"
                            >
                              <FolderIcon className="w-3.5 h-3.5 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                              <span>{f.name}</span>
                            </Link>
                          ))}
                        </div>
                      </div>
                    )}

                    <div className="flex items-center justify-between pb-3 border-b border-[#CFC7B2] dark:border-[#38332C]">
                      <div className="flex items-center gap-2">
                        <Database className="w-4 h-4 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                        <h3 className="font-newsreader text-lg font-medium text-[#26211B] dark:text-[#F0EAE1]">
                          Recent Deliberations &amp; Meetings
                        </h3>
                      </div>
                      <Link
                        href="/portfolio"
                        className="text-xs font-semibold text-[#75581F] dark:text-[#D4AA50] hover:underline inline-flex items-center gap-1"
                      >
                        <span>Open Portfolio</span>
                        <ArrowRight className="w-3.5 h-3.5" />
                      </Link>
                    </div>

                    {decisions.length === 0 ? (
                      <div className="py-10 text-center space-y-3">
                        <p className="text-sm text-[#524B42] dark:text-[#B5AC9D]">
                          No deliberations or meetings recorded yet.
                        </p>
                        <Link
                          href="/dashboard?action=new"
                          className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-[#181614] dark:bg-[#D4AA50] text-[#FAF6EC] dark:text-[#181614] text-xs font-semibold"
                        >
                          <span>Start First Decision</span>
                          <ArrowRight className="w-3.5 h-3.5" />
                        </Link>
                      </div>
                    ) : (
                      <div className="divide-y divide-[#CFC7B2] dark:divide-[#38332C]">
                        {decisions.slice(0, 7).map((d) => (
                          <Link
                            key={d.id}
                            href={`/decisions/${d.id}`}
                            className="py-3.5 flex items-center justify-between gap-4 hover:bg-[#F2ECE0]/70 dark:hover:bg-[#181614]/60 -mx-3 px-3 rounded-lg transition group"
                          >
                            <div className="min-w-0 flex items-center gap-3">
                              <span className="font-mono text-xs text-[#524B42] dark:text-[#B5AC9D] shrink-0 w-9">
                                #{d.id}
                              </span>
                              <div className="min-w-0">
                                <p className="text-sm font-medium text-[#26211B] dark:text-[#F0EAE1] group-hover:text-[#75581F] dark:group-hover:text-[#D4AA50] transition truncate">
                                  {d.title}
                                </p>
                                <p className="text-xs text-[#524B42] dark:text-[#B5AC9D] mt-0.5">
                                  {new Date(d.created_at).toLocaleDateString()}
                                  {d.domain ? ` • ${d.domain}` : ""}
                                </p>
                              </div>
                            </div>

                            <div className="flex items-center gap-2.5 shrink-0">
                              <span
                                className={`text-[11px] font-semibold uppercase tracking-wider px-2.5 py-0.5 rounded-full ${
                                  d.status === "decided"
                                    ? "bg-emerald-500/10 text-[#0F9D68] dark:text-emerald-400 border border-[#0F9D68]/25"
                                    : "bg-amber-500/10 text-[#B45309] dark:text-amber-400 border border-amber-500/25"
                                }`}
                              >
                                {d.status === "decided" ? "Decided" : "Evaluating"}
                              </span>
                              <ArrowRight className="w-3.5 h-3.5 text-[#524B42] dark:text-[#B5AC9D] group-hover:translate-x-0.5 transition" />
                            </div>
                          </Link>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {/* TAB 3: SECURITY & EXPORT */}
                {activeTab === "security" && (
                  <div className="space-y-6">
                    {/* Data Residency & DPDP Compliance (Pure Brass/Emerald — Zero Blue) */}
                    <div className="p-5 rounded-xl bg-[#F2ECE0] dark:bg-[#181614] border border-[#CFC7B2] dark:border-[#38332C] space-y-4">
                      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-3 border-b border-[#CFC7B2] dark:border-[#38332C]">
                        <div className="flex items-center gap-2">
                          <ShieldCheck className="w-4 h-4 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                          <span className="text-xs font-bold uppercase tracking-wider text-[#26211B] dark:text-[#F0EAE1]">
                            Data Sovereignty &amp; DPDP Compliance
                          </span>
                        </div>
                        <span className="font-mono text-xs font-semibold px-2.5 py-0.5 rounded-full bg-[#FAF6EC] dark:bg-[#221F1C] border border-[#8F6E2A]/40 dark:border-[#D4AA50]/40 text-[#75581F] dark:text-[#D4AA50] self-start sm:self-auto">
                          AWS ap-south-1
                        </span>
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 text-xs">
                        <div>
                          <div className="font-mono uppercase text-[11px] font-bold text-[#75581F] dark:text-[#D4AA50]">
                            Primary Residency
                          </div>
                          <div className="font-semibold text-[#26211B] dark:text-[#F0EAE1] mt-1">
                            India (Mumbai Region)
                          </div>
                          <p className="text-[#524B42] dark:text-[#B5AC9D] mt-0.5 leading-snug">
                            Aligned with Indian DPDP Act 2023 workspace isolation standards.
                          </p>
                        </div>

                        <div>
                          <div className="font-mono uppercase text-[11px] font-bold text-[#75581F] dark:text-[#D4AA50]">
                            Model Retention
                          </div>
                          <div className="font-semibold text-[#0F9D68] dark:text-emerald-400 mt-1">
                            Zero Training Retention
                          </div>
                          <p className="text-[#524B42] dark:text-[#B5AC9D] mt-0.5 leading-snug">
                            Audio and decision records are never used to train external models.
                          </p>
                        </div>

                        <div>
                          <div className="font-mono uppercase text-[11px] font-bold text-[#75581F] dark:text-[#D4AA50]">
                            Authentication
                          </div>
                          <div className="font-semibold text-[#26211B] dark:text-[#F0EAE1] mt-1">
                            {currentUser.oauth_provider === "google" ? "Google OAuth 2.0" : "Encrypted Password"}
                          </div>
                          <p className="text-[#524B42] dark:text-[#B5AC9D] mt-0.5 leading-snug">
                            Scoped JWT session with owner-verified folder access.
                          </p>
                        </div>
                      </div>
                    </div>

                    {/* Password Management */}
                    <div className="pb-6 border-b border-[#CFC7B2] dark:border-[#38332C] space-y-4">
                      <div className="flex items-center justify-between gap-4">
                        <div>
                          <h3 className="text-sm font-semibold text-[#26211B] dark:text-[#F0EAE1]">
                            Password &amp; Access
                          </h3>
                          <p className="text-xs text-[#524B42] dark:text-[#B5AC9D] mt-0.5">
                            {currentUser.oauth_provider === "google"
                              ? "Signed in through Google Workspace SSO."
                              : "Update the password used for email authentication."}
                          </p>
                        </div>

                        {currentUser.oauth_provider !== "google" && (
                          <button
                            type="button"
                            onClick={() => setShowPasswordSection((prev) => !prev)}
                            className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg border border-[#CFC7B2] dark:border-[#38332C] bg-[#F2ECE0] dark:bg-[#181614] text-xs font-semibold text-[#26211B] dark:text-[#F0EAE1] hover:border-[#8F6E2A] dark:hover:border-[#D4AA50] cursor-pointer"
                          >
                            <span>{showPasswordSection ? "Close" : "Change Password"}</span>
                            {showPasswordSection ? (
                              <ChevronUp className="w-3.5 h-3.5" />
                            ) : (
                              <ChevronDown className="w-3.5 h-3.5" />
                            )}
                          </button>
                        )}
                      </div>

                      {showPasswordSection && currentUser.oauth_provider !== "google" && (
                        <form
                          onSubmit={handlePasswordSubmit}
                          className="p-5 rounded-xl bg-[#F2ECE0] dark:bg-[#181614] border border-[#CFC7B2] dark:border-[#38332C] space-y-4 max-w-lg"
                        >
                          {passwordError && (
                            <div className="p-3 rounded-lg border border-rose-500/30 bg-rose-50 dark:bg-rose-950/50 text-rose-700 dark:text-rose-300 text-xs flex items-center gap-2">
                              <AlertCircle className="w-4 h-4 shrink-0" />
                              <span>{passwordError}</span>
                            </div>
                          )}
                          {passwordSuccess && (
                            <div className="p-3 rounded-lg border border-emerald-500/30 bg-emerald-50 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-300 text-xs flex items-center gap-2">
                              <CheckCircle2 className="w-4 h-4 shrink-0" />
                              <span>{passwordSuccess}</span>
                            </div>
                          )}

                          <div>
                            <label
                              htmlFor="current-password"
                              className="block text-xs font-semibold text-[#26211B] dark:text-[#F0EAE1] mb-1"
                            >
                              Current Password
                            </label>
                            <input
                              id="current-password"
                              type={showPasswordText ? "text" : "password"}
                              required
                              value={currentPassword}
                              onChange={(e) => setCurrentPassword(e.target.value)}
                              placeholder="Enter current password"
                              className="w-full px-3.5 py-2 text-xs bg-white dark:bg-[#221F1C] border border-[#CFC7B2] dark:border-[#38332C] rounded-lg text-[#26211B] dark:text-[#F0EAE1] focus:outline-none focus:border-[#8F6E2A] dark:focus:border-[#D4AA50]"
                            />
                          </div>

                          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                            <div>
                              <label
                                htmlFor="new-password"
                                className="block text-xs font-semibold text-[#26211B] dark:text-[#F0EAE1] mb-1"
                              >
                                New Password
                              </label>
                              <input
                                id="new-password"
                                type={showPasswordText ? "text" : "password"}
                                required
                                value={newPassword}
                                onChange={(e) => setNewPassword(e.target.value)}
                                placeholder="8+ characters"
                                className="w-full px-3.5 py-2 text-xs bg-white dark:bg-[#221F1C] border border-[#CFC7B2] dark:border-[#38332C] rounded-lg text-[#26211B] dark:text-[#F0EAE1] focus:outline-none focus:border-[#8F6E2A] dark:focus:border-[#D4AA50]"
                              />
                            </div>
                            <div>
                              <label
                                htmlFor="confirm-password"
                                className="block text-xs font-semibold text-[#26211B] dark:text-[#F0EAE1] mb-1"
                              >
                                Confirm New Password
                              </label>
                              <input
                                id="confirm-password"
                                type={showPasswordText ? "text" : "password"}
                                required
                                value={confirmPassword}
                                onChange={(e) => setConfirmPassword(e.target.value)}
                                placeholder="Re-type new password"
                                className="w-full px-3.5 py-2 text-xs bg-white dark:bg-[#221F1C] border border-[#CFC7B2] dark:border-[#38332C] rounded-lg text-[#26211B] dark:text-[#F0EAE1] focus:outline-none focus:border-[#8F6E2A] dark:focus:border-[#D4AA50]"
                              />
                            </div>
                          </div>

                          <div className="flex items-center justify-between pt-1">
                            <button
                              type="button"
                              onClick={() => setShowPasswordText(!showPasswordText)}
                              className="text-xs text-[#524B42] dark:text-[#B5AC9D] hover:text-[#26211B] dark:hover:text-[#F0EAE1] inline-flex items-center gap-1 cursor-pointer"
                            >
                              {showPasswordText ? (
                                <EyeOff className="w-3.5 h-3.5" />
                              ) : (
                                <Eye className="w-3.5 h-3.5" />
                              )}
                              <span>{showPasswordText ? "Hide characters" : "Show characters"}</span>
                            </button>

                            <button
                              type="submit"
                              disabled={passwordLoading || !isPasswordValid}
                              className="px-4 py-2 bg-[#181614] dark:bg-[#D4AA50] text-[#FAF6EC] dark:text-[#181614] font-semibold text-xs rounded-lg transition disabled:opacity-50 cursor-pointer"
                            >
                              {passwordLoading ? "Updating..." : "Save New Password"}
                            </button>
                          </div>
                        </form>
                      )}
                    </div>

                    {/* Export Archive */}
                    <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
                      <div>
                        <h3 className="text-sm font-semibold text-[#26211B] dark:text-[#F0EAE1]">
                          Export Decision Archive
                        </h3>
                        <p className="text-xs text-[#524B42] dark:text-[#B5AC9D] mt-0.5 max-w-md">
                          Download a portable JSON bundle containing all {folders.length} workspaces and {decisions.length} decision records.
                        </p>
                      </div>

                      <button
                        type="button"
                        onClick={handleExportArchive}
                        disabled={exportingData}
                        className="inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-lg border border-[#CFC7B2] dark:border-[#38332C] bg-[#F2ECE0] dark:bg-[#181614] hover:border-[#8F6E2A] dark:hover:border-[#D4AA50] text-[#26211B] dark:text-[#F0EAE1] text-xs font-semibold transition shrink-0 cursor-pointer"
                      >
                        <Download className="w-3.5 h-3.5 text-[#75581F] dark:text-[#D4AA50]" aria-hidden="true" />
                        <span>{exportingData ? "Bundling..." : "Download Archive (.json)"}</span>
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </AppShell>
  );
}
