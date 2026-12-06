-- MiniShop schema. Runs once, the first time the MariaDB volume is created.
--
-- The 'shop' user itself is created by the mariadb image from the
-- MARIADB_USER / MARIADB_PASSWORD env vars (so the password is not in this
-- file). Here we just make the databases and give shop access to all three.

CREATE DATABASE IF NOT EXISTS auth_db;
CREATE DATABASE IF NOT EXISTS catalog_db;
CREATE DATABASE IF NOT EXISTS orders_db;

GRANT ALL PRIVILEGES ON auth_db.* TO 'shop'@'%';
GRANT ALL PRIVILEGES ON catalog_db.* TO 'shop'@'%';
GRANT ALL PRIVILEGES ON orders_db.* TO 'shop'@'%';
FLUSH PRIVILEGES;

-- auth service
USE auth_db;
CREATE TABLE IF NOT EXISTS users (
    id INT AUTO_INCREMENT PRIMARY KEY,
    email VARCHAR(255) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(20) NOT NULL DEFAULT 'customer',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- catalog service
USE catalog_db;
CREATE TABLE IF NOT EXISTS products (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    description TEXT,
    price DECIMAL(10, 2) NOT NULL,
    stock INT NOT NULL DEFAULT 0,
    image_url VARCHAR(255),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- orders service
-- product_name and unit_price are copied in at order time, so old orders
-- still look right if a product is renamed, repriced or deleted later.
USE orders_db;
CREATE TABLE IF NOT EXISTS orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    user_email VARCHAR(255) NOT NULL,
    total DECIMAL(10, 2) NOT NULL,
    created_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    id INT AUTO_INCREMENT PRIMARY KEY,
    order_id INT NOT NULL,
    product_id INT NOT NULL,
    product_name VARCHAR(100) NOT NULL,
    unit_price DECIMAL(10, 2) NOT NULL,
    quantity INT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
);
