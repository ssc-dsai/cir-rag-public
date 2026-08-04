import { useState, useEffect } from "react";
import {
    Dialog,
    DialogSurface,
    DialogBody,
    DialogTitle,
    DialogContent,
    DialogActions,
    Button
} from "@fluentui/react-components";
import { SparkleFilled } from "@fluentui/react-icons";

import styles from "./WelcomeDialog.module.css";

interface WelcomeDialogProps {
    appVersion?: string;
    chatModel?: string;
    embedModel?: string;
    datasetLastUpdated?: string;
    codeDeployedAt?: string;
    dataSources?: string[];
}

const STORAGE_KEY = "cir-rag-welcome-acknowledged";

const formatDate = (isoString?: string): string => {
    if (!isoString) return "N/A";
    try {
        const date = new Date(isoString);
        return date.toLocaleDateString(undefined, {
            year: "numeric",
            month: "short",
            day: "numeric",
            hour: "2-digit",
            minute: "2-digit"
        });
    } catch {
        return isoString;
    }
};

export const WelcomeDialog = ({
    appVersion = "1.0.0",
    chatModel = "GPT-4o",
    embedModel = "text-embedding-3-large",
    datasetLastUpdated,
    codeDeployedAt,
    dataSources = []
}: WelcomeDialogProps) => {
    const [isOpen, setIsOpen] = useState(false);

    useEffect(() => {
        // Check if user has already acknowledged the dialog
        const acknowledged = sessionStorage.getItem(STORAGE_KEY);
        if (!acknowledged) {
            setIsOpen(true);
        }
    }, []);

    const handleAcknowledge = () => {
        sessionStorage.setItem(STORAGE_KEY, "true");
        setIsOpen(false);
    };

    return (
        <Dialog open={isOpen} modalType="alert">
            <DialogSurface
                className={styles.dialogSurface}
                style={{ background: "#ffffff", backgroundColor: "#ffffff" }}
            >
                <DialogBody>
                    <DialogTitle className={styles.dialogTitle}>
                        <SparkleFilled fontSize={32} primaryFill="rgba(115, 118, 225, 1)" />
                        <span className={styles.titleText}>IM Chatbot</span>
                    </DialogTitle>
                    <DialogContent className={styles.dialogContent}>
                        <p className={styles.welcomeText}>
                            Welcome to the Incident Management (IM) Chatbot.
                        </p>
                        <p className={styles.descriptionText}>
                            This AI-powered assistant helps you query and analyze incident data
                            from the CIR database. You can ask questions in natural language,
                            request visualizations, and explore incident patterns.
                        </p>
                        <div className={styles.disclaimerBox}>
                            <strong>Important:</strong> This tool is for authorized use only.
                            AI-generated responses should be verified before making decisions.
                            Do not enter sensitive personal information.
                        </div>
                        <div className={styles.metadataSection}>
                            <div className={styles.metadataSectionTitle}>Data Freshness</div>
                            <div className={styles.versionInfo}>
                                <div className={styles.versionRow}>
                                    <span className={styles.versionLabel}>Dataset Updated:</span>
                                    <span className={styles.versionValue}>{formatDate(datasetLastUpdated)}</span>
                                </div>
                                <div className={styles.versionRow}>
                                    <span className={styles.versionLabel}>Code Deployed:</span>
                                    <span className={styles.versionValue}>{formatDate(codeDeployedAt)}</span>
                                </div>
                            </div>
                        </div>
                        {dataSources.length > 0 && (
                            <div className={styles.metadataSection}>
                                <div className={styles.metadataSectionTitle}>Data Sources</div>
                                <div className={styles.dataSourcesList}>
                                    {dataSources.map((source, index) => (
                                        <div key={index} className={styles.dataSourceItem}>{source}</div>
                                    ))}
                                </div>
                            </div>
                        )}
                        <div className={styles.metadataSection}>
                            <div className={styles.metadataSectionTitle}>System Information</div>
                            <div className={styles.versionInfo}>
                                <div className={styles.versionRow}>
                                    <span className={styles.versionLabel}>Version:</span>
                                    <span className={styles.versionValue}>{appVersion}</span>
                                </div>
                                <div className={styles.versionRow}>
                                    <span className={styles.versionLabel}>Chat Model:</span>
                                    <span className={styles.versionValue}>{chatModel}</span>
                                </div>
                                <div className={styles.versionRow}>
                                    <span className={styles.versionLabel}>Embedding Model:</span>
                                    <span className={styles.versionValue}>{embedModel}</span>
                                </div>
                            </div>
                        </div>
                    </DialogContent>
                    <DialogActions className={styles.dialogActions}>
                        <Button appearance="primary" onClick={handleAcknowledge} className={styles.acknowledgeButton}>
                            I Understand - Continue
                        </Button>
                    </DialogActions>
                </DialogBody>
            </DialogSurface>
        </Dialog>
    );
};
