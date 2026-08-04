import { Outlet } from "react-router-dom";

import styles from "./Layout.module.css";


const Layout = () => {
    return (
        <div className={styles.layout}>
            <header className={styles.header} role={"banner"}>
                <div className={styles.headerContainer}>
                    <h4 className={styles.headerRightText}>OpenAI + PostgreSQL</h4>
                </div>
            </header>

            <Outlet />
        </div>
    );
};

export default Layout;
