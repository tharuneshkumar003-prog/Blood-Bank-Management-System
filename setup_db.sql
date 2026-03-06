-- Create Database
CREATE DATABASE IF NOT EXISTS blood_bank_db;
USE blood_bank_db;

-- 1. Users Table (Core Auth Table)
CREATE TABLE IF NOT EXISTS Users (
    user_id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    email VARCHAR(255) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    role ENUM('Admin', 'Donor', 'Hospital') NOT NULL,
    contact_number VARCHAR(15),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 2. Donors Table (Medical Info)
CREATE TABLE IF NOT EXISTS Donors (
    user_id INT PRIMARY KEY,
    blood_group VARCHAR(5) NOT NULL,
    age INT NOT NULL,
    weight FLOAT NOT NULL,
    last_donation_date DATE DEFAULT NULL,
    FOREIGN KEY (user_id) REFERENCES Users(user_id) ON DELETE CASCADE
);

-- 3. Blood Inventory Table
CREATE TABLE IF NOT EXISTS Blood_Inventory (
    blood_group VARCHAR(5) PRIMARY KEY,
    quantity_ml INT DEFAULT 0
);

-- 4. Blood Requests Table (For Hospitals)
CREATE TABLE IF NOT EXISTS Blood_Requests (
    request_id INT AUTO_INCREMENT PRIMARY KEY,
    hospital_user_id INT,
    blood_group VARCHAR(5) NOT NULL,
    quantity_needed_ml INT NOT NULL,
    request_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    status ENUM('Pending', 'Approved', 'Rejected') DEFAULT 'Pending',
    FOREIGN KEY (hospital_user_id) REFERENCES Users(user_id) ON DELETE CASCADE
);

-- Initialize Inventory with 0ml for all groups
INSERT IGNORE INTO Blood_Inventory (blood_group, quantity_ml) VALUES 
('A+'), ('A-'), ('B+'), ('B-'), ('AB+'), ('AB-'), ('O+'), ('O-');

-- Admin Accounts
INSERT IGNORE INTO Users (name, email, password_hash, role) VALUES ('tharun',    'admin1@bloodbank.com', 'admin123', 'Admin');
INSERT IGNORE INTO Users (name, email, password_hash, role) VALUES ('tharunesh', 'admin2@bloodbank.com', 'admin456', 'Admin');
