"""Universe loader for Big-Three indices (S&P 500, NASDAQ-100, Dow 30),
Macro/Credit ETFs, and Healthcare/Biotech 200.

Deduplicates all symbols into `companies` + `instruments` and maps memberships
in `universe_pack_members`. Supports FMP constituent APIs, CSV files, and a
built-in starter pack of Macro/Credit ETFs and flagship Biotech names.
"""

from __future__ import annotations

import csv
import html
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

import httpx

from bfc.config import Settings
from bfc.db import Database


@dataclass(frozen=True)
class UniverseEntry:
    ticker: str
    name: str
    sector: str = "Unknown"
    industry: str = "Unknown"
    is_etf: bool = False
    is_clinical_stage: bool = False
    pack_code: str = "sp500"
    weight_pct: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


MACRO_CREDIT_ETFS: list[UniverseEntry] = [
    UniverseEntry("SPY", "SPDR S&P 500 ETF Trust", "Index", "Broad Market", True, False, "macro_credit_etfs"),
    UniverseEntry("QQQ", "Invesco QQQ Trust (NASDAQ-100)", "Index", "Large Cap Growth", True, False, "macro_credit_etfs"),
    UniverseEntry("DIA", "SPDR Dow Jones Industrial Average ETF", "Index", "Large Cap Value", True, False, "macro_credit_etfs"),
    UniverseEntry("IWM", "iShares Russell 2000 ETF", "Index", "Small Cap", True, False, "macro_credit_etfs"),
    UniverseEntry("TLT", "iShares 20+ Year Treasury Bond ETF", "Fixed Income", "US Treasuries", True, False, "macro_credit_etfs"),
    UniverseEntry("IEF", "iShares 7-10 Year Treasury Bond ETF", "Fixed Income", "US Treasuries", True, False, "macro_credit_etfs"),
    UniverseEntry("SHY", "iShares 1-3 Year Treasury Bond ETF", "Fixed Income", "US Treasuries", True, False, "macro_credit_etfs"),
    UniverseEntry("HYG", "iShares iBoxx High Yield Corporate Bond ETF", "Fixed Income", "High Yield Credit", True, False, "macro_credit_etfs"),
    UniverseEntry("JNK", "SPDR Bloomberg High Yield Bond ETF", "Fixed Income", "High Yield Credit", True, False, "macro_credit_etfs"),
    UniverseEntry("LQD", "iShares iBoxx Investment Grade Corporate Bond ETF", "Fixed Income", "IG Credit", True, False, "macro_credit_etfs"),
    UniverseEntry("BKLN", "Invesco Senior Loan ETF", "Fixed Income", "Leveraged Loans", True, False, "macro_credit_etfs"),
    UniverseEntry("XBI", "SPDR S&P Biotech ETF", "Healthcare", "Biotechnology", True, False, "macro_credit_etfs"),
    UniverseEntry("IBB", "iShares Biotechnology ETF", "Healthcare", "Biotechnology", True, False, "macro_credit_etfs"),
    UniverseEntry("XLV", "Health Care Select Sector SPDR", "Healthcare", "Healthcare", True, False, "macro_credit_etfs"),
    UniverseEntry("XLK", "Technology Select Sector SPDR", "Technology", "Technology", True, False, "macro_credit_etfs"),
    UniverseEntry("SMH", "VanEck Semiconductor ETF", "Technology", "Semiconductors", True, False, "macro_credit_etfs"),
    UniverseEntry("XLF", "Financial Select Sector SPDR", "Financials", "Financials", True, False, "macro_credit_etfs"),
    UniverseEntry("XLE", "Energy Select Sector SPDR", "Energy", "Energy", True, False, "macro_credit_etfs"),
    UniverseEntry("XLI", "Industrial Select Sector SPDR", "Industrials", "Industrials", True, False, "macro_credit_etfs"),
    UniverseEntry("XLY", "Consumer Discretionary Select Sector SPDR", "Consumer Discretionary", "Consumer", True, False, "macro_credit_etfs"),
    UniverseEntry("XLP", "Consumer Staples Select Sector SPDR", "Consumer Staples", "Consumer", True, False, "macro_credit_etfs"),
    UniverseEntry("XLU", "Utilities Select Sector SPDR", "Utilities", "Utilities", True, False, "macro_credit_etfs"),
    UniverseEntry("XLB", "Materials Select Sector SPDR", "Materials", "Materials", True, False, "macro_credit_etfs"),
    UniverseEntry("XLRE", "Real Estate Select Sector SPDR", "Real Estate", "Real Estate", True, False, "macro_credit_etfs"),
    UniverseEntry("XLC", "Communication Services Select Sector SPDR", "Communication Services", "Communications", True, False, "macro_credit_etfs"),
    UniverseEntry("GLD", "SPDR Gold Shares", "Commodities", "Gold", True, False, "macro_credit_etfs"),
    UniverseEntry("UUP", "Invesco DB US Dollar Index Bullish Fund", "Macro", "FX", True, False, "macro_credit_etfs"),
]

# Starter anchor set for Healthcare & Biotech (extendable via CSV or FMP ETF holdings for XBI/IBB)
STARTER_BIOTECH_NAMES: list[UniverseEntry] = [
    UniverseEntry("VRTX", "Vertex Pharmaceuticals", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("REGN", "Regeneron Pharmaceuticals", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("ALNY", "Alnylam Pharmaceuticals", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("BMRN", "BioMarin Pharmaceutical", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("ARGX", "argenx SE", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("SRPT", "Sarepta Therapeutics", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("IONS", "Ionis Pharmaceuticals", "Healthcare", "Biotechnology", False, True, "healthcare_biotech_200"),
    UniverseEntry("MRNA", "Moderna Inc.", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("EXEL", "Exelixis Inc.", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("NBIX", "Neurocrine Biosciences", "Healthcare", "Biotechnology", False, False, "healthcare_biotech_200"),
    UniverseEntry("PCVX", "Vaxcyte Inc.", "Healthcare", "Biotechnology", False, True, "healthcare_biotech_200"),
    UniverseEntry("VKTX", "Viking Therapeutics", "Healthcare", "Biotechnology", False, True, "healthcare_biotech_200"),
    UniverseEntry("CRNX", "Crinetics Pharmaceuticals", "Healthcare", "Biotechnology", False, True, "healthcare_biotech_200"),
    UniverseEntry("ROIV", "Roivant Sciences", "Healthcare", "Biotechnology", False, True, "healthcare_biotech_200"),
    UniverseEntry("CYTK", "Cytokinetics Inc.", "Healthcare", "Biotechnology", False, True, "healthcare_biotech_200"),
]

# High-Beta Growth, AI Infra, Power/Nuclear, Space/Defense, Fintech, Global ADRs & Crypto Equities
GROWTH_ADRS_LEADERS: list[UniverseEntry] = [
    # Flagship AI Foundation Models, Recent Blockbuster 2025-2026 IPOs & High-Beta AI/Space/Fintech Leaders
    UniverseEntry("ANT", "Anthropic PBC", "Information Technology", "AI Foundation Models & Software", False, False, "growth_adrs_leaders"),
    UniverseEntry("SKHY", "SK hynix Inc.", "Information Technology", "Semiconductors & HBM AI Memory", False, False, "growth_adrs_leaders"),
    UniverseEntry("CBRS", "Cerebras Systems Inc.", "Information Technology", "Wafer-Scale AI Compute", False, False, "growth_adrs_leaders"),
    UniverseEntry("TEM", "Tempus AI, Inc.", "Healthcare", "Clinical & Genomic AI", False, True, "growth_adrs_leaders"),
    UniverseEntry("MDLN", "Medline Inc.", "Healthcare", "Medical Supply Chain & Devices", False, False, "growth_adrs_leaders"),
    UniverseEntry("VG", "Venture Global, Inc.", "Energy", "LNG Export Infrastructure", False, False, "growth_adrs_leaders"),
    UniverseEntry("SAIL", "SailPoint, Inc.", "Information Technology", "Identity Cybersecurity", False, False, "growth_adrs_leaders"),
    UniverseEntry("CHYM", "Chime Financial, Inc.", "Financials", "Consumer Neobank & Fintech", False, False, "growth_adrs_leaders"),
    UniverseEntry("CRCL", "Circle Internet Group", "Financials", "Stablecoin & Digital Payment Rails", False, False, "growth_adrs_leaders"),
    UniverseEntry("NAVN", "Navan, Inc.", "Information Technology", "AI Travel & Expense SaaS", False, False, "growth_adrs_leaders"),
    UniverseEntry("FIG", "Figma, Inc.", "Information Technology", "Collaborative Design SaaS", False, False, "growth_adrs_leaders"),
    UniverseEntry("KLAR", "Klarna Group plc", "Financials", "AI Payments & Commerce", False, False, "growth_adrs_leaders"),
    UniverseEntry("KRMN", "Karman Holdings Inc.", "Industrials", "Space & Missile Defense Subsystems", False, False, "growth_adrs_leaders"),
    UniverseEntry("BLSH", "Bullish", "Financials", "Institutional Digital Asset Exchange", False, False, "growth_adrs_leaders"),
    UniverseEntry("FLY", "Firefly Aerospace Inc.", "Industrials", "Orbital & Lunar Space Launch", False, False, "growth_adrs_leaders"),
    UniverseEntry("BETA", "BETA Technologies, Inc.", "Industrials", "Electric Aviation & Defense eVTOL", False, False, "growth_adrs_leaders"),
    UniverseEntry("VRT", "Vertiv Holdings Co", "Industrials", "AI Data Center Power", False, False, "growth_adrs_leaders"),
    UniverseEntry("OKLO", "Oklo Inc.", "Utilities", "Small Modular Nuclear", False, False, "growth_adrs_leaders"),
    UniverseEntry("CCJ", "Cameco Corporation", "Energy", "Uranium & Nuclear", False, False, "growth_adrs_leaders"),
    UniverseEntry("LEU", "Centrus Energy Corp.", "Energy", "Nuclear Fuel", False, False, "growth_adrs_leaders"),
    UniverseEntry("RKLB", "Rocket Lab USA Inc.", "Industrials", "Aerospace & Space", False, False, "growth_adrs_leaders"),
    UniverseEntry("ASTS", "AST SpaceMobile Inc.", "Communication Services", "Satellite Broadband", False, False, "growth_adrs_leaders"),
    UniverseEntry("IONQ", "IonQ Inc.", "Information Technology", "Quantum Computing", False, False, "growth_adrs_leaders"),
    UniverseEntry("KTOS", "Kratos Defense & Security", "Industrials", "Defense Drones", False, False, "growth_adrs_leaders"),
    UniverseEntry("AVAV", "AeroVironment Inc.", "Industrials", "Unmanned Defense", False, False, "growth_adrs_leaders"),
    UniverseEntry("JOBY", "Joby Aviation Inc.", "Industrials", "eVTOL Mobility", False, False, "growth_adrs_leaders"),
    UniverseEntry("ACHR", "Archer Aviation Inc.", "Industrials", "eVTOL Mobility", False, False, "growth_adrs_leaders"),
    UniverseEntry("CLS", "Celestica Inc.", "Information Technology", "AI Hardware EMS", False, False, "growth_adrs_leaders"),
    UniverseEntry("COHR", "Coherent Corp.", "Information Technology", "Optical Networking", False, False, "growth_adrs_leaders"),
    UniverseEntry("ALAB", "Astera Labs Inc.", "Information Technology", "AI Interconnects", False, False, "growth_adrs_leaders"),
    UniverseEntry("MRVL", "Marvell Technology Inc.", "Information Technology", "Custom AI Silicon", False, False, "growth_adrs_leaders"),
    UniverseEntry("NET", "Cloudflare Inc.", "Information Technology", "Edge Cloud & Security", False, False, "growth_adrs_leaders"),
    UniverseEntry("SNOW", "Snowflake Inc.", "Information Technology", "Cloud Data Platform", False, False, "growth_adrs_leaders"),
    UniverseEntry("MDB", "MongoDB Inc.", "Information Technology", "Developer Databases", False, False, "growth_adrs_leaders"),
    UniverseEntry("GTLB", "GitLab Inc.", "Information Technology", "DevSecOps", False, False, "growth_adrs_leaders"),
    UniverseEntry("S", "SentinelOne Inc.", "Information Technology", "AI Cybersecurity", False, False, "growth_adrs_leaders"),
    UniverseEntry("DUOL", "Duolingo Inc.", "Consumer Discretionary", "Consumer AI EdTech", False, False, "growth_adrs_leaders"),
    UniverseEntry("SPOT", "Spotify Technology S.A.", "Communication Services", "Audio Streaming", False, False, "growth_adrs_leaders"),
    UniverseEntry("SHOP", "Shopify Inc.", "Information Technology", "E-Commerce Platform", False, False, "growth_adrs_leaders"),
    UniverseEntry("CAVA", "CAVA Group Inc.", "Consumer Discretionary", "Fast Casual Growth", False, False, "growth_adrs_leaders"),
    UniverseEntry("HIMS", "Hims & Hers Health Inc.", "Healthcare", "Digital Health", False, False, "growth_adrs_leaders"),
    UniverseEntry("SOFI", "SoFi Technologies Inc.", "Financials", "Digital Banking & Fintech", False, False, "growth_adrs_leaders"),
    UniverseEntry("AFRM", "Affirm Holdings Inc.", "Financials", "BNPL & Consumer Credit", False, False, "growth_adrs_leaders"),
    UniverseEntry("UPST", "Upstart Holdings Inc.", "Financials", "AI Lending", False, False, "growth_adrs_leaders"),
    UniverseEntry("TOST", "Toast Inc.", "Information Technology", "Restaurant Fintech", False, False, "growth_adrs_leaders"),
    UniverseEntry("RBLX", "Roblox Corporation", "Communication Services", "Interactive Gaming", False, False, "growth_adrs_leaders"),
    UniverseEntry("RDDT", "Reddit Inc.", "Communication Services", "Social & AI Data Licensing", False, False, "growth_adrs_leaders"),
    UniverseEntry("CVNA", "Carvana Co.", "Consumer Discretionary", "Online Auto Retail", False, False, "growth_adrs_leaders"),
    # Global Flagship ADRs & Commodity Leaders (Critical Supply-Chain Read-Throughs)
    UniverseEntry("TSM", "Taiwan Semiconductor Mfg. (ADR)", "Information Technology", "Semiconductor Foundry", False, False, "growth_adrs_leaders"),
    UniverseEntry("NVO", "Novo Nordisk A/S (ADR)", "Healthcare", "GLP-1 Pharmaceuticals", False, False, "growth_adrs_leaders"),
    UniverseEntry("BABA", "Alibaba Group Holding (ADR)", "Consumer Discretionary", "China Cloud & E-Commerce", False, False, "growth_adrs_leaders"),
    UniverseEntry("PDD", "PDD Holdings Inc. (ADR)", "Consumer Discretionary", "Global Value E-Commerce", False, False, "growth_adrs_leaders"),
    UniverseEntry("JD", "JD.com Inc. (ADR)", "Consumer Discretionary", "China E-Commerce & Logistics", False, False, "growth_adrs_leaders"),
    UniverseEntry("NU", "Nu Holdings Ltd.", "Financials", "LatAm Digital Banking", False, False, "growth_adrs_leaders"),
    UniverseEntry("SE", "Sea Limited (ADR)", "Communication Services", "SE Asia Gaming & Commerce", False, False, "growth_adrs_leaders"),
    UniverseEntry("SAP", "SAP SE (ADR)", "Information Technology", "Enterprise Cloud ERP", False, False, "growth_adrs_leaders"),
    UniverseEntry("SONY", "Sony Group Corporation (ADR)", "Consumer Discretionary", "Gaming, Music & Sensors", False, False, "growth_adrs_leaders"),
    UniverseEntry("TM", "Toyota Motor Corp. (ADR)", "Consumer Discretionary", "Global Autos & Hybrids", False, False, "growth_adrs_leaders"),
    UniverseEntry("RIO", "Rio Tinto Group (ADR)", "Materials", "Diversified Metals & Copper", False, False, "growth_adrs_leaders"),
    UniverseEntry("BHP", "BHP Group Limited (ADR)", "Materials", "Diversified Mining & Copper", False, False, "growth_adrs_leaders"),
    UniverseEntry("VALE", "Vale S.A. (ADR)", "Materials", "Iron Ore & Base Metals", False, False, "growth_adrs_leaders"),
    UniverseEntry("AEM", "Agnico Eagle Mines Ltd.", "Materials", "Gold Mining", False, False, "growth_adrs_leaders"),
    UniverseEntry("WPM", "Wheaton Precious Metals", "Materials", "Precious Metals Streaming", False, False, "growth_adrs_leaders"),
    # Crypto-Adjacent Equities & US Spot Crypto ETFs
    UniverseEntry("IBIT", "iShares Bitcoin Trust ETF", "Financials", "Spot Bitcoin ETF", True, False, "growth_adrs_leaders"),
    UniverseEntry("FBTC", "Fidelity Wise Origin Bitcoin Fund", "Financials", "Spot Bitcoin ETF", True, False, "growth_adrs_leaders"),
    UniverseEntry("ETHA", "iShares Ethereum Trust ETF", "Financials", "Spot Ethereum ETF", True, False, "growth_adrs_leaders"),
    UniverseEntry("MARA", "MARA Holdings Inc.", "Financials", "Bitcoin Mining & Treasury", False, False, "growth_adrs_leaders"),
    UniverseEntry("RIOT", "Riot Platforms Inc.", "Financials", "Bitcoin Mining & Power", False, False, "growth_adrs_leaders"),
    UniverseEntry("CLSK", "CleanSpark Inc.", "Financials", "Bitcoin Mining", False, False, "growth_adrs_leaders"),
    UniverseEntry("IREN", "IREN Limited", "Information Technology", "AI Cloud & Bitcoin Data Centers", False, False, "growth_adrs_leaders"),
    UniverseEntry("HUT", "Hut 8 Corp.", "Information Technology", "Energy & Digital Infrastructure", False, False, "growth_adrs_leaders"),
]


# Real Economy & Mid-Cap Cyclicals 200 (flattens S&P 500 mega-cap skew across 10 sectors)
REAL_ECONOMY_MIDCAP_200: list[UniverseEntry] = [
    # Materials & Chemicals (31)
    UniverseEntry("CC", "The Chemours Company", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("WLK", "Westlake Corporation", "Materials", "Commodity Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("OLN", "Olin Corporation", "Materials", "Commodity Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("CE", "Celanese Corporation", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("HUN", "Huntsman Corporation", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("ASH", "Ashland Inc.", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("EMN", "Eastman Chemical Company", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("RPM", "RPM International Inc.", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("FUL", "H.B. Fuller Company", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("AXTA", "Axalta Coating Systems Ltd.", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("CBT", "Cabot Corporation", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("TROX", "Tronox Holdings plc", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("AA", "Alcoa Corporation", "Materials", "Aluminum", False, False, "real_economy_midcap_200"),
    UniverseEntry("CLF", "Cleveland-Cliffs Inc.", "Materials", "Steel", False, False, "real_economy_midcap_200"),
    UniverseEntry("CMC", "Commercial Metals Company", "Materials", "Steel", False, False, "real_economy_midcap_200"),
    UniverseEntry("RS", "Reliance, Inc.", "Materials", "Steel", False, False, "real_economy_midcap_200"),
    UniverseEntry("ATI", "ATI Inc.", "Materials", "Specialty Metals", False, False, "real_economy_midcap_200"),
    UniverseEntry("CRS", "Carpenter Technology Corporation", "Materials", "Specialty Metals", False, False, "real_economy_midcap_200"),
    UniverseEntry("MP", "MP Materials Corp.", "Materials", "Rare Earth & Critical Minerals", False, False, "real_economy_midcap_200"),
    UniverseEntry("SQM", "Sociedad Quimica y Minera de Chile", "Materials", "Lithium & Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("LPX", "Louisiana-Pacific Corporation", "Materials", "Forest Products & Building Materials", False, False, "real_economy_midcap_200"),
    UniverseEntry("EXP", "Eagle Materials Inc.", "Materials", "Construction Materials", False, False, "real_economy_midcap_200"),
    UniverseEntry("SON", "Sonoco Products Company", "Materials", "Paper & Plastic Packaging", False, False, "real_economy_midcap_200"),
    UniverseEntry("GPK", "Graphic Packaging Holding Company", "Materials", "Paper & Plastic Packaging", False, False, "real_economy_midcap_200"),
    UniverseEntry("SLGN", "Silgan Holdings Inc.", "Materials", "Metal & Plastic Containers", False, False, "real_economy_midcap_200"),
    UniverseEntry("CCK", "Crown Holdings, Inc.", "Materials", "Metal & Plastic Containers", False, False, "real_economy_midcap_200"),
    UniverseEntry("TECK", "Teck Resources Limited", "Materials", "Copper & Diversified Mining", False, False, "real_economy_midcap_200"),
    UniverseEntry("SCCO", "Southern Copper Corporation", "Materials", "Copper", False, False, "real_economy_midcap_200"),
    UniverseEntry("KGC", "Kinross Gold Corporation", "Materials", "Gold Mining", False, False, "real_economy_midcap_200"),
    UniverseEntry("NEU", "NewMarket Corporation", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    UniverseEntry("AVNT", "Avient Corporation", "Materials", "Specialty Chemicals", False, False, "real_economy_midcap_200"),
    # Energy — Mid-Cap E&P, Services, Refiners, LNG & Tankers (26)
    UniverseEntry("PR", "Permian Resources Corporation", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("CHRD", "Chord Energy Corporation", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("MTDR", "Matador Resources Company", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("MGY", "Magnolia Oil & Gas Corporation", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("OVV", "Ovintiv Inc.", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("AR", "Antero Resources Corporation", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("RRC", "Range Resources Corporation", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("CNX", "CNX Resources Corporation", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("NOG", "Northern Oil and Gas, Inc.", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("MUR", "Murphy Oil Corporation", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("SM", "SM Energy Company", "Energy", "Oil & Gas Exploration & Production", False, False, "real_economy_midcap_200"),
    UniverseEntry("PBF", "PBF Energy Inc.", "Energy", "Oil & Gas Refining & Marketing", False, False, "real_economy_midcap_200"),
    UniverseEntry("DK", "Delek US Holdings, Inc.", "Energy", "Oil & Gas Refining & Marketing", False, False, "real_economy_midcap_200"),
    UniverseEntry("DINO", "HF Sinclair Corporation", "Energy", "Oil & Gas Refining & Marketing", False, False, "real_economy_midcap_200"),
    UniverseEntry("WFRD", "Weatherford International plc", "Energy", "Oil & Gas Equipment & Services", False, False, "real_economy_midcap_200"),
    UniverseEntry("NOV", "NOV Inc.", "Energy", "Oil & Gas Equipment & Services", False, False, "real_economy_midcap_200"),
    UniverseEntry("FTI", "TechnipFMC plc", "Energy", "Oil & Gas Equipment & Services", False, False, "real_economy_midcap_200"),
    UniverseEntry("VAL", "Valaris Limited", "Energy", "Offshore Drilling", False, False, "real_economy_midcap_200"),
    UniverseEntry("RIG", "Transocean Ltd.", "Energy", "Offshore Drilling", False, False, "real_economy_midcap_200"),
    UniverseEntry("TDW", "Tidewater Inc.", "Energy", "Offshore Marine Services", False, False, "real_economy_midcap_200"),
    UniverseEntry("HP", "Helmerich & Payne, Inc.", "Energy", "Oil & Gas Drilling", False, False, "real_economy_midcap_200"),
    UniverseEntry("PTEN", "Patterson-UTI Energy, Inc.", "Energy", "Oil & Gas Equipment & Services", False, False, "real_economy_midcap_200"),
    UniverseEntry("LNG", "Cheniere Energy, Inc.", "Energy", "LNG Export & Infrastructure", False, False, "real_economy_midcap_200"),
    UniverseEntry("AM", "Antero Midstream Corporation", "Energy", "Oil & Gas Storage & Transportation", False, False, "real_economy_midcap_200"),
    UniverseEntry("STNG", "Scorpio Tankers Inc.", "Energy", "Energy Shipping & Tankers", False, False, "real_economy_midcap_200"),
    UniverseEntry("VNOM", "Viper Energy, Inc.", "Energy", "Oil & Gas Royalties", False, False, "real_economy_midcap_200"),
    # Industrials — Freight/Trucking, Building Supply, HVAC, Infrastructure & Machinery (28)
    UniverseEntry("SAIA", "Saia, Inc.", "Industrials", "LTL Trucking & Freight", False, False, "real_economy_midcap_200"),
    UniverseEntry("XPO", "XPO, Inc.", "Industrials", "LTL Trucking & Freight", False, False, "real_economy_midcap_200"),
    UniverseEntry("KNX", "Knight-Swift Transportation Holdings", "Industrials", "Truckload Freight", False, False, "real_economy_midcap_200"),
    UniverseEntry("SNDR", "Schneider National, Inc.", "Industrials", "Truckload & Intermodal Freight", False, False, "real_economy_midcap_200"),
    UniverseEntry("WERN", "Werner Enterprises, Inc.", "Industrials", "Truckload Freight", False, False, "real_economy_midcap_200"),
    UniverseEntry("MATX", "Matson, Inc.", "Industrials", "Marine Shipping & Logistics", False, False, "real_economy_midcap_200"),
    UniverseEntry("GXO", "GXO Logistics, Inc.", "Industrials", "Contract Logistics", False, False, "real_economy_midcap_200"),
    UniverseEntry("R", "Ryder System, Inc.", "Industrials", "Fleet & Supply Chain Solutions", False, False, "real_economy_midcap_200"),
    UniverseEntry("BLDR", "Builders FirstSource, Inc.", "Industrials", "Building Products", False, False, "real_economy_midcap_200"),
    UniverseEntry("OC", "Owens Corning", "Industrials", "Building Products", False, False, "real_economy_midcap_200"),
    UniverseEntry("WSO", "Watsco, Inc.", "Industrials", "HVAC Distribution", False, False, "real_economy_midcap_200"),
    UniverseEntry("SITE", "SiteOne Landscape Supply, Inc.", "Industrials", "Building & Landscape Distribution", False, False, "real_economy_midcap_200"),
    UniverseEntry("TREX", "Trex Company, Inc.", "Industrials", "Building Products", False, False, "real_economy_midcap_200"),
    UniverseEntry("AAON", "AAON, Inc.", "Industrials", "Commercial HVAC", False, False, "real_economy_midcap_200"),
    UniverseEntry("MTZ", "MasTec, Inc.", "Industrials", "Infrastructure Engineering", False, False, "real_economy_midcap_200"),
    UniverseEntry("DY", "Dycom Industries, Inc.", "Industrials", "Telecom & Fiber Infrastructure", False, False, "real_economy_midcap_200"),
    UniverseEntry("MOD", "Modine Manufacturing Company", "Industrials", "Thermal Management & Data Center Cooling", False, False, "real_economy_midcap_200"),
    UniverseEntry("AGCO", "AGCO Corporation", "Industrials", "Agricultural Machinery", False, False, "real_economy_midcap_200"),
    UniverseEntry("OSK", "Oshkosh Corporation", "Industrials", "Specialty Vehicles & Machinery", False, False, "real_economy_midcap_200"),
    UniverseEntry("TKR", "The Timken Company", "Industrials", "Industrial Bearings & Motion", False, False, "real_economy_midcap_200"),
    UniverseEntry("RBC", "RBC Bearings Incorporated", "Industrials", "Aerospace & Industrial Bearings", False, False, "real_economy_midcap_200"),
    UniverseEntry("BWXT", "BWX Technologies, Inc.", "Industrials", "Nuclear Components & Defense", False, False, "real_economy_midcap_200"),
    UniverseEntry("KBR", "KBR, Inc.", "Industrials", "Engineering & Defense Services", False, False, "real_economy_midcap_200"),
    UniverseEntry("WSC", "WillScot Holdings Corporation", "Industrials", "Modular Space & Storage", False, False, "real_economy_midcap_200"),
    UniverseEntry("CW", "Curtiss-Wright Corporation", "Industrials", "Aerospace & Nuclear Defense", False, False, "real_economy_midcap_200"),
    UniverseEntry("HXL", "Hexcel Corporation", "Industrials", "Aerospace Composites", False, False, "real_economy_midcap_200"),
    UniverseEntry("FLS", "Flowserve Corporation", "Industrials", "Flow Control & Industrial Pumps", False, False, "real_economy_midcap_200"),
    UniverseEntry("NVT", "nVent Electric plc", "Industrials", "Electrical Enclosures & Thermal", False, False, "real_economy_midcap_200"),
    # Financials — Regional Banks, BDCs/Private Credit, Boutique IB & Specialty Insurance (26)
    UniverseEntry("ZION", "Zions Bancorporation, N.A.", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("EWBC", "East West Bancorp, Inc.", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("WAL", "Western Alliance Bancorporation", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("FHN", "First Horizon Corporation", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("CFR", "Cullen/Frost Bankers, Inc.", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("BOKF", "BOK Financial Corporation", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("COLB", "Columbia Banking System, Inc.", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("ALLY", "Ally Financial Inc.", "Financials", "Auto & Consumer Finance", False, False, "real_economy_midcap_200"),
    UniverseEntry("ARCC", "Ares Capital Corporation", "Financials", "Private Credit BDC", False, False, "real_economy_midcap_200"),
    UniverseEntry("OBDC", "Blue Owl Capital Corporation", "Financials", "Private Credit BDC", False, False, "real_economy_midcap_200"),
    UniverseEntry("MAIN", "Main Street Capital Corporation", "Financials", "Private Credit BDC", False, False, "real_economy_midcap_200"),
    UniverseEntry("BXSL", "Blackstone Secured Lending Fund", "Financials", "Private Credit BDC", False, False, "real_economy_midcap_200"),
    UniverseEntry("STWD", "Starwood Property Trust, Inc.", "Financials", "Commercial Mortgage REIT", False, False, "real_economy_midcap_200"),
    UniverseEntry("EVR", "Evercore Inc.", "Financials", "Investment Banking & Advisory", False, False, "real_economy_midcap_200"),
    UniverseEntry("JEF", "Jefferies Financial Group Inc.", "Financials", "Investment Banking & Capital Markets", False, False, "real_economy_midcap_200"),
    UniverseEntry("LAZ", "Lazard, Inc.", "Financials", "Investment Banking & Advisory", False, False, "real_economy_midcap_200"),
    UniverseEntry("HLI", "Houlihan Lokey, Inc.", "Financials", "Restructuring & M&A Advisory", False, False, "real_economy_midcap_200"),
    UniverseEntry("LPLA", "LPL Financial Holdings Inc.", "Financials", "Wealth Management", False, False, "real_economy_midcap_200"),
    UniverseEntry("KNSL", "Kinsale Capital Group, Inc.", "Financials", "Specialty E&S Insurance", False, False, "real_economy_midcap_200"),
    UniverseEntry("RLI", "RLI Corp.", "Financials", "Specialty P&C Insurance", False, False, "real_economy_midcap_200"),
    UniverseEntry("VLY", "Valley National Bancorp", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("WTFC", "Wintrust Financial Corporation", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("FCNCA", "First Citizens BancShares, Inc.", "Financials", "Regional Banks", False, False, "real_economy_midcap_200"),
    UniverseEntry("SLM", "SLM Corporation", "Financials", "Consumer Finance", False, False, "real_economy_midcap_200"),
    UniverseEntry("CG", "The Carlyle Group Inc.", "Financials", "Alternative Asset Management", False, False, "real_economy_midcap_200"),
    UniverseEntry("OWL", "Blue Owl Capital Inc.", "Financials", "Alternative Asset Management", False, False, "real_economy_midcap_200"),
    # Consumer Discretionary — Homebuilders, Auto Dealers/Parts, Restaurants & Retail (24)
    UniverseEntry("TOL", "Toll Brothers, Inc.", "Consumer Discretionary", "Homebuilding", False, False, "real_economy_midcap_200"),
    UniverseEntry("BROS", "Dutch Bros Inc.", "Consumer Discretionary", "Restaurants", False, False, "real_economy_midcap_200"),
    UniverseEntry("KBH", "KB Home", "Consumer Discretionary", "Homebuilding", False, False, "real_economy_midcap_200"),
    UniverseEntry("MTH", "Meritage Homes Corporation", "Consumer Discretionary", "Homebuilding", False, False, "real_economy_midcap_200"),
    UniverseEntry("AN", "AutoNation, Inc.", "Consumer Discretionary", "Automotive Retail", False, False, "real_economy_midcap_200"),
    UniverseEntry("LAD", "Lithia Motors, Inc.", "Consumer Discretionary", "Automotive Retail", False, False, "real_economy_midcap_200"),
    UniverseEntry("PAG", "Penske Automotive Group, Inc.", "Consumer Discretionary", "Automotive Retail", False, False, "real_economy_midcap_200"),
    UniverseEntry("BWA", "BorgWarner Inc.", "Consumer Discretionary", "Auto Parts & Equipment", False, False, "real_economy_midcap_200"),
    UniverseEntry("LEA", "Lear Corporation", "Consumer Discretionary", "Auto Parts & Equipment", False, False, "real_economy_midcap_200"),
    UniverseEntry("ALV", "Autoliv, Inc.", "Consumer Discretionary", "Auto Safety Systems", False, False, "real_economy_midcap_200"),
    UniverseEntry("GT", "The Goodyear Tire & Rubber Company", "Consumer Discretionary", "Tires & Rubber", False, False, "real_economy_midcap_200"),
    UniverseEntry("WING", "Wingstop Inc.", "Consumer Discretionary", "Restaurants", False, False, "real_economy_midcap_200"),
    UniverseEntry("TXRH", "Texas Roadhouse, Inc.", "Consumer Discretionary", "Restaurants", False, False, "real_economy_midcap_200"),
    UniverseEntry("SHAK", "Shake Shack Inc.", "Consumer Discretionary", "Restaurants", False, False, "real_economy_midcap_200"),
    UniverseEntry("DKS", "DICK'S Sporting Goods, Inc.", "Consumer Discretionary", "Specialty Retail", False, False, "real_economy_midcap_200"),
    UniverseEntry("FIVE", "Five Below, Inc.", "Consumer Discretionary", "Discount Specialty Retail", False, False, "real_economy_midcap_200"),
    UniverseEntry("BURL", "Burlington Stores, Inc.", "Consumer Discretionary", "Off-Price Retail", False, False, "real_economy_midcap_200"),
    UniverseEntry("ANF", "Abercrombie & Fitch Co.", "Consumer Discretionary", "Apparel Retail", False, False, "real_economy_midcap_200"),
    UniverseEntry("CROX", "Crocs, Inc.", "Consumer Discretionary", "Footwear", False, False, "real_economy_midcap_200"),
    UniverseEntry("ONON", "On Holding AG", "Consumer Discretionary", "Athletic Footwear & Apparel", False, False, "real_economy_midcap_200"),
    UniverseEntry("RH", "RH", "Consumer Discretionary", "Home Furnishings", False, False, "real_economy_midcap_200"),
    UniverseEntry("WHR", "Whirlpool Corporation", "Consumer Discretionary", "Household Appliances", False, False, "real_economy_midcap_200"),
    UniverseEntry("BC", "Brunswick Corporation", "Consumer Discretionary", "Marine & Leisure Products", False, False, "real_economy_midcap_200"),
    UniverseEntry("PII", "Polaris Inc.", "Consumer Discretionary", "Powersports & Leisure", False, False, "real_economy_midcap_200"),
    # Consumer Staples — Foodservice Distributors, Ag Ingredients & Mid-Cap CPG (16)
    UniverseEntry("USFD", "US Foods Holding Corp.", "Consumer Staples", "Food Distributors", False, False, "real_economy_midcap_200"),
    UniverseEntry("PFGC", "Performance Food Group Company", "Consumer Staples", "Food Distributors", False, False, "real_economy_midcap_200"),
    UniverseEntry("BJ", "BJ's Wholesale Club Holdings, Inc.", "Consumer Staples", "Warehouse Clubs", False, False, "real_economy_midcap_200"),
    UniverseEntry("SFM", "Sprouts Farmers Market, Inc.", "Consumer Staples", "Specialty Grocery", False, False, "real_economy_midcap_200"),
    UniverseEntry("INGR", "Ingredion Incorporated", "Consumer Staples", "Agricultural & Food Ingredients", False, False, "real_economy_midcap_200"),
    UniverseEntry("DAR", "Darling Ingredients Inc.", "Consumer Staples", "Food & Renewable Ingredients", False, False, "real_economy_midcap_200"),
    UniverseEntry("POST", "Post Holdings, Inc.", "Consumer Staples", "Packaged Foods", False, False, "real_economy_midcap_200"),
    UniverseEntry("FLO", "Flowers Foods, Inc.", "Consumer Staples", "Packaged Foods", False, False, "real_economy_midcap_200"),
    UniverseEntry("CALM", "Cal-Maine Foods, Inc.", "Consumer Staples", "Agricultural Products", False, False, "real_economy_midcap_200"),
    UniverseEntry("PPC", "Pilgrim's Pride Corporation", "Consumer Staples", "Poultry & Protein", False, False, "real_economy_midcap_200"),
    UniverseEntry("CELH", "Celsius Holdings, Inc.", "Consumer Staples", "Energy Beverages", False, False, "real_economy_midcap_200"),
    UniverseEntry("ELF", "e.l.f. Beauty, Inc.", "Consumer Staples", "Personal Care & Cosmetics", False, False, "real_economy_midcap_200"),
    UniverseEntry("SAM", "The Boston Beer Company, Inc.", "Consumer Staples", "Brewers", False, False, "real_economy_midcap_200"),
    UniverseEntry("FIZZ", "National Beverage Corp.", "Consumer Staples", "Soft Drinks", False, False, "real_economy_midcap_200"),
    UniverseEntry("COKE", "Coca-Cola Consolidated, Inc.", "Consumer Staples", "Soft Drinks", False, False, "real_economy_midcap_200"),
    UniverseEntry("ACI", "Albertsons Companies, Inc.", "Consumer Staples", "Food Retail", False, False, "real_economy_midcap_200"),
    # Real Estate — Industrial, Net-Lease, Specialty, Sunbelt & Office REITs (16)
    UniverseEntry("REXR", "Rexford Industrial Realty, Inc.", "Real Estate", "Industrial REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("STAG", "STAG Industrial, Inc.", "Real Estate", "Industrial REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("FR", "First Industrial Realty Trust, Inc.", "Real Estate", "Industrial REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("EGP", "EastGroup Properties, Inc.", "Real Estate", "Industrial REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("CUBE", "CubeSmart", "Real Estate", "Self-Storage REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("RHP", "Ryman Hospitality Properties, Inc.", "Real Estate", "Hotel & Resort REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("OHI", "Omega Healthcare Investors, Inc.", "Real Estate", "Health Care REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("SLG", "SL Green Realty Corp.", "Real Estate", "Office REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("VNO", "Vornado Realty Trust", "Real Estate", "Office REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("HIW", "Highwoods Properties, Inc.", "Real Estate", "Office REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("ADC", "Agree Realty Corporation", "Real Estate", "Net-Lease Retail REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("NNN", "NNN REIT, Inc.", "Real Estate", "Net-Lease Retail REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("LAMR", "Lamar Advertising Company", "Real Estate", "Outdoor Advertising REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("GLPI", "Gaming and Leisure Properties, Inc.", "Real Estate", "Gaming & Experiential REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("AMH", "American Homes 4 Rent", "Real Estate", "Single-Family Residential REITs", False, False, "real_economy_midcap_200"),
    UniverseEntry("ELS", "Equity LifeStyle Properties, Inc.", "Real Estate", "Manufactured Housing REITs", False, False, "real_economy_midcap_200"),
    # Information Technology — Optical, Semi Equipment/Materials, Industrial & Vertical Software (14)
    UniverseEntry("FN", "Fabrinet", "Information Technology", "Optical Manufacturing", False, False, "real_economy_midcap_200"),
    UniverseEntry("ONTO", "Onto Innovation Inc.", "Information Technology", "Semiconductor Equipment", False, False, "real_economy_midcap_200"),
    UniverseEntry("MKSI", "MKS Instruments, Inc.", "Information Technology", "Semiconductor Equipment", False, False, "real_economy_midcap_200"),
    UniverseEntry("ENTG", "Entegris, Inc.", "Information Technology", "Semiconductor Materials", False, False, "real_economy_midcap_200"),
    UniverseEntry("LSCC", "Lattice Semiconductor Corporation", "Information Technology", "Semiconductors", False, False, "real_economy_midcap_200"),
    UniverseEntry("CRUS", "Cirrus Logic, Inc.", "Information Technology", "Semiconductors", False, False, "real_economy_midcap_200"),
    UniverseEntry("CRDO", "Credo Technology Group Holding Ltd", "Information Technology", "AI Connectivity Semiconductors", False, False, "real_economy_midcap_200"),
    UniverseEntry("RMBS", "Rambus Inc.", "Information Technology", "Memory Interface Semiconductors", False, False, "real_economy_midcap_200"),
    UniverseEntry("DT", "Dynatrace, Inc.", "Information Technology", "Observability & Cloud Software", False, False, "real_economy_midcap_200"),
    UniverseEntry("ESTC", "Elastic N.V.", "Information Technology", "Search & Observability Software", False, False, "real_economy_midcap_200"),
    UniverseEntry("IOT", "Samsara Inc.", "Information Technology", "Industrial IoT Software", False, False, "real_economy_midcap_200"),
    UniverseEntry("TENB", "Tenable Holdings, Inc.", "Information Technology", "Cybersecurity Software", False, False, "real_economy_midcap_200"),
    UniverseEntry("MANH", "Manhattan Associates, Inc.", "Information Technology", "Supply Chain Software", False, False, "real_economy_midcap_200"),
    UniverseEntry("GWRE", "Guidewire Software, Inc.", "Information Technology", "Insurance Core Software", False, False, "real_economy_midcap_200"),
    # Utilities — Independent Power Producers, Regional Electric, Gas & Water LDCs (11)
    UniverseEntry("TLN", "Talen Energy Corporation", "Utilities", "Independent Power Producers", False, False, "real_economy_midcap_200"),
    UniverseEntry("OGE", "OGE Energy Corp.", "Utilities", "Electric Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("IDA", "IDACORP, Inc.", "Utilities", "Electric Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("POR", "Portland General Electric Company", "Utilities", "Electric Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("BKH", "Black Hills Corporation", "Utilities", "Multi-Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("NJR", "New Jersey Resources Corporation", "Utilities", "Gas Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("SR", "Spire Inc.", "Utilities", "Gas Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("SWX", "Southwest Gas Holdings, Inc.", "Utilities", "Gas Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("CWT", "California Water Service Group", "Utilities", "Water Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("NFG", "National Fuel Gas Company", "Utilities", "Integrated Gas Utilities", False, False, "real_economy_midcap_200"),
    UniverseEntry("CWEN", "Clearway Energy, Inc.", "Utilities", "Renewable Power Producers", False, False, "real_economy_midcap_200"),
    # Communication Services — Streaming, Media, Fiber, Satellite & Gaming (8)
    UniverseEntry("ROKU", "Roku, Inc.", "Communication Services", "Streaming & Connected TV", False, False, "real_economy_midcap_200"),
    UniverseEntry("PINS", "Pinterest, Inc.", "Communication Services", "Social & Visual Discovery", False, False, "real_economy_midcap_200"),
    UniverseEntry("NYT", "The New York Times Company", "Communication Services", "Digital Publishing", False, False, "real_economy_midcap_200"),
    UniverseEntry("IRDM", "Iridium Communications Inc.", "Communication Services", "Satellite Communications", False, False, "real_economy_midcap_200"),
    UniverseEntry("LUMN", "Lumen Technologies, Inc.", "Communication Services", "Fiber & Enterprise Telecom", False, False, "real_economy_midcap_200"),
    UniverseEntry("DKNG", "DraftKings Inc.", "Communication Services", "Digital Sports Entertainment", False, False, "real_economy_midcap_200"),
    UniverseEntry("CABO", "Cable One, Inc.", "Communication Services", "Broadband & Cable", False, False, "real_economy_midcap_200"),
    UniverseEntry("ZG", "Zillow Group, Inc.", "Communication Services", "Real Estate Media & Marketplace", False, False, "real_economy_midcap_200"),
]


def _crypto(
    ticker: str,
    name: str,
    industry: str,
    cg_id: str,
    *,
    yf_sym: str | None = None,
    hl_sym: str | None = None,
    llama_chain: str | None = None,
    llama_protocol: str | None = None,
    deribit: str | None = None,
) -> UniverseEntry:
    return UniverseEntry(
        ticker=ticker,
        name=name,
        sector="Crypto",
        industry=industry,
        is_etf=False,
        is_clinical_stage=False,
        pack_code="crypto_top_30",
        metadata={
            "asset_class": "crypto",
            "coingecko_id": cg_id,
            "yf_symbol": yf_sym or f"{ticker}-USD",
            "hl_symbol": hl_sym or ticker,
            "llama_chain": llama_chain,
            "llama_protocol": llama_protocol,
            "deribit_currency": deribit,
        },
    )


# Top 30 Liquid Crypto Assets (L1, L2, DeFi, AI & RWA Tokens — Native 13-Desk Crypto Routing)
CRYPTO_TOP_30: list[UniverseEntry] = [
    _crypto("BTC", "Bitcoin", "Layer-1 Store of Value", "bitcoin", llama_chain="Bitcoin", deribit="BTC"),
    _crypto("ETH", "Ethereum", "Layer-1 Smart Contracts", "ethereum", llama_chain="Ethereum", deribit="ETH"),
    _crypto("SOL", "Solana", "Layer-1 High-Throughput", "solana", llama_chain="Solana", deribit="SOL"),
    _crypto("XRP", "XRP", "Payments & Settlement", "ripple", llama_chain="XRPL"),
    _crypto("BNB", "BNB", "Exchange & Smart Chain L1", "binancecoin", llama_chain="BSC"),
    _crypto("DOGE", "Dogecoin", "Meme / High-Beta Liquidity", "dogecoin"),
    _crypto("ADA", "Cardano", "Layer-1 Smart Contracts", "cardano", llama_chain="Cardano"),
    _crypto("AVAX", "Avalanche", "Layer-1 Subnets", "avalanche-2", llama_chain="Avalanche"),
    _crypto("SUI", "Sui", "Move Layer-1", "sui", yf_sym="SUI20947-USD", llama_chain="Sui"),
    _crypto("LINK", "Chainlink", "Oracles & CCIP Middleware", "chainlink", llama_protocol="chainlink"),
    _crypto("HYPE", "Hyperliquid", "On-Chain Perps DEX & L1", "hyperliquid", yf_sym="HYPE32196-USD", llama_chain="Hyperliquid", llama_protocol="hyperliquid"),
    _crypto("AAVE", "Aave", "DeFi Lending Blue-Chip", "aave", llama_protocol="aave"),
    _crypto("UNI", "Uniswap", "DeFi Spot DEX", "uniswap", yf_sym="UNI7083-USD", llama_protocol="uniswap"),
    _crypto("TAO", "Bittensor", "Decentralized AI Network", "bittensor", yf_sym="TAO22974-USD"),
    _crypto("NEAR", "NEAR Protocol", "AI & Sharded Layer-1", "near", llama_chain="Near"),
    _crypto("RENDER", "Render", "Decentralized GPU Compute", "render-token"),
    _crypto("ARB", "Arbitrum", "Ethereum L2 Rollup", "arbitrum", llama_chain="Arbitrum"),
    _crypto("OP", "Optimism", "Ethereum L2 Superchain", "optimism", llama_chain="Optimism"),
    _crypto("ONDO", "Ondo Finance", "Tokenized RWAs & Treasuries", "ondo-finance", llama_protocol="ondo-finance"),
    _crypto("ENA", "Ethena", "Synthetic Dollar & Basis Yield", "ethena", llama_protocol="ethena"),
    _crypto("PENDLE", "Pendle", "DeFi Yield Tokenization", "pendle", llama_protocol="pendle"),
    _crypto("LTC", "Litecoin", "Payments Proof-of-Work", "litecoin"),
    _crypto("DOT", "Polkadot", "Interoperable Layer-0", "polkadot"),
    _crypto("ATOM", "Cosmos Hub", "IBC Interchain Hub", "cosmos"),
    _crypto("APT", "Aptos", "Move Layer-1", "aptos", yf_sym="APT21794-USD", llama_chain="Aptos"),
    _crypto("INJ", "Injective", "DeFi Derivatives L1", "injective-protocol", llama_chain="Injective"),
    _crypto("SEI", "Sei", "Parallelized Trading L1", "sei-network", llama_chain="Sei"),
    _crypto("LDO", "Lido DAO", "ETH Liquid Staking", "lido-dao", llama_protocol="lido"),
    _crypto("MKR", "Maker / Sky", "DeFi Stablecoin & RWA", "maker", llama_protocol="sky-lending"),
    _crypto("TIA", "Celestia", "Modular Data Availability", "celestia"),
]


def upsert_universe_entries(db: Database, entries: Iterable[UniverseEntry]) -> int:
    """Idempotently upserts companies, primary equity/ETF instruments, and pack memberships."""
    count = 0
    with db.connection() as conn:
        for e in entries:
            ticker = e.ticker.strip().upper().replace(".", "-")
            row = conn.execute(
                """
                INSERT INTO companies (ticker, name, sector, industry, is_etf, is_clinical_stage, metadata)
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (ticker) DO UPDATE
                SET name = COALESCE(NULLIF(EXCLUDED.name, ''), companies.name),
                    sector = CASE WHEN EXCLUDED.sector <> 'Unknown' THEN EXCLUDED.sector ELSE companies.sector END,
                    industry = CASE WHEN EXCLUDED.industry <> 'Unknown' THEN EXCLUDED.industry ELSE companies.industry END,
                    is_etf = companies.is_etf OR EXCLUDED.is_etf,
                    is_clinical_stage = companies.is_clinical_stage OR EXCLUDED.is_clinical_stage,
                    metadata = companies.metadata || EXCLUDED.metadata
                RETURNING id
                """,
                (ticker, e.name, e.sector, e.industry, e.is_etf, e.is_clinical_stage, json.dumps(e.metadata or {})),
            ).fetchone()
            assert row is not None
            cid = row["id"]

            inst_kind = "crypto" if e.sector == "Crypto" else ("etf" if e.is_etf else "equity")
            conn.execute(
                """
                INSERT INTO instruments (company_id, kind, symbol)
                VALUES (%s, %s, %s)
                ON CONFLICT (kind, symbol) DO NOTHING
                """,
                (cid, inst_kind, ticker),
            )
            conn.execute(
                """
                INSERT INTO universe_pack_members (pack_code, company_id, weight_pct)
                VALUES (%s, %s, %s)
                ON CONFLICT (pack_code, company_id) DO UPDATE
                SET weight_pct = COALESCE(EXCLUDED.weight_pct, universe_pack_members.weight_pct)
                """,
                (e.pack_code, cid, e.weight_pct),
            )
            count += 1
        conn.commit()
    return count


def load_pack_from_csv(path: Path, pack_code: str) -> list[UniverseEntry]:
    """Loads ticker rows from a CSV with columns: ticker,name[,sector,industry,is_clinical_stage]."""
    out: list[UniverseEntry] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            ticker = (row.get("ticker") or row.get("symbol") or "").strip().upper()
            if not ticker:
                continue
            out.append(
                UniverseEntry(
                    ticker=ticker,
                    name=(row.get("name") or ticker).strip(),
                    sector=(row.get("sector") or "Unknown").strip(),
                    industry=(row.get("industry") or "Unknown").strip(),
                    is_etf=(row.get("is_etf", "").lower() == "true"),
                    is_clinical_stage=(row.get("is_clinical_stage", "").lower() == "true"),
                    pack_code=pack_code,
                )
            )
    return out


def fetch_fmp_index_constituents(settings: Settings) -> list[UniverseEntry]:
    """Fetches live S&P 500, NASDAQ-100, Dow 30, and XBI/IBB holdings via FMP API."""
    if not settings.fmp_api_key:
        raise ValueError("FMP_API_KEY is required to fetch live index constituents from FMP")

    base = "https://financialmodelingprep.com/stable"
    endpoints = [
        ("sp500", f"{base}/sp500-constituent"),
        ("nasdaq100", f"{base}/nasdaq-constituent"),
        ("dow30", f"{base}/dowjones-constituent"),
    ]
    entries: list[UniverseEntry] = []

    with httpx.Client(timeout=30.0) as client:
        for pack_code, url in endpoints:
            resp = client.get(url, params={"apikey": settings.fmp_api_key})
            resp.raise_for_status()
            for item in resp.json():
                sym = (item.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                entries.append(
                    UniverseEntry(
                        ticker=sym,
                        name=item.get("name") or sym,
                        sector=item.get("sector") or "Unknown",
                        industry=item.get("subSector") or item.get("industry") or "Unknown",
                        pack_code=pack_code,
                    )
                )

        # Pull XBI & IBB holdings for the Healthcare & Biotech 200 pack
        seen_bio: set[str] = set()
        for etf in ("XBI", "IBB"):
            resp = client.get(
                f"{base}/etf/holdings",
                params={"symbol": etf, "apikey": settings.fmp_api_key},
            )
            if resp.status_code != 200:
                continue
            for item in resp.json():
                sym = (item.get("asset") or item.get("symbol") or "").strip().upper()
                if not sym or not sym.isalpha() or len(sym) > 5 or sym in seen_bio:
                    continue
                seen_bio.add(sym)
                entries.append(
                    UniverseEntry(
                        ticker=sym,
                        name=item.get("name") or sym,
                        sector="Healthcare",
                        industry="Biotechnology",
                        pack_code="healthcare_biotech_200",
                        weight_pct=item.get("weightPercentage"),
                    )
                )
                if len(seen_bio) >= 200:
                    break

    return entries


class _HTMLTableParser(HTMLParser):
    """Minimal zero-dependency HTML table extractor for public index pages."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._in_table = 0
        self._in_row = False
        self._in_cell = False
        self._cur_table: list[list[str]] = []
        self._cur_row: list[str] = []
        self._cur_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._in_table += 1
            if self._in_table == 1:
                self._cur_table = []
        elif tag == "tr" and self._in_table == 1:
            self._in_row = True
            self._cur_row = []
        elif tag in ("td", "th") and self._in_row and self._in_table == 1:
            self._in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._in_cell and self._in_table == 1:
            self._in_cell = False
            txt = re.sub(r"\s+", " ", html.unescape("".join(self._cur_cell))).strip()
            txt = re.sub(r"\[\d+\]", "", txt).strip()
            self._cur_row.append(txt)
        elif tag == "tr" and self._in_row and self._in_table == 1:
            self._in_row = False
            if self._cur_row:
                self._cur_table.append(self._cur_row)
        elif tag == "table" and self._in_table > 0:
            if self._in_table == 1 and self._cur_table:
                self.tables.append(self._cur_table)
            self._in_table -= 1

    def handle_data(self, data: str) -> None:
        if self._in_cell and self._in_table == 1:
            self._cur_cell.append(data)


def _extract_wiki_table(html_text: str, required_headers: set[str]) -> list[dict[str, str]]:
    parser = _HTMLTableParser()
    parser.feed(html_text)
    for tbl in parser.tables:
        if len(tbl) < 25:
            continue
        headers = [h.lower().strip() for h in tbl[0]]
        sym_col = next((i for i, h in enumerate(headers) if any(req == h or req in h for req in required_headers)), None)
        if sym_col is None:
            continue
        rows: list[dict[str, str]] = []
        valid_syms = 0
        for r in tbl[1:]:
            if len(r) <= sym_col:
                continue
            cand = r[sym_col].strip().upper()
            if re.fullmatch(r"[A-Z]{1,5}([.-][A-Z])?", cand):
                valid_syms += 1
            rows.append({headers[i]: r[i] for i in range(min(len(headers), len(r)))})
        if valid_syms >= 25:
            return rows
    return []


def _parse_ssga_xlsx(raw_bytes: bytes, pack_code: str, default_sector: str = "Unknown", default_industry: str = "Unknown") -> list[UniverseEntry]:
    """Zero-dependency parser for State Street SPDR official daily holdings .xlsx files."""
    zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        shared = ["".join(si.itertext()) for si in ET.fromstring(zf.read("xl/sharedStrings.xml")).findall("s:si", ns)]

    sheet = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
    header_map: dict[str, int] | None = None
    entries: list[UniverseEntry] = []

    for row in sheet.findall(".//s:sheetData/s:row", ns):
        vals: list[str] = []
        for cell in row.findall("s:c", ns):
            v = cell.find("s:v", ns)
            if v is None or v.text is None:
                vals.append("")
            elif cell.attrib.get("t") == "s":
                vals.append(shared[int(v.text)].strip())
            else:
                vals.append(v.text.strip())
        if not vals:
            continue
        lower = [v.lower() for v in vals]
        if header_map is None:
            if "ticker" in lower and "name" in lower:
                header_map = {name: idx for idx, name in enumerate(lower)}
            continue

        t_idx = header_map["ticker"]
        n_idx = header_map["name"]
        w_idx = header_map.get("weight")
        s_idx = header_map.get("sector")

        if len(vals) <= max(t_idx, n_idx):
            continue
        sym = vals[t_idx].strip().upper().replace(".", "-")
        if not sym or not re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", sym) or sym in ("CASH", "USD"):
            continue
        name = vals[n_idx].strip() or sym
        wt: float | None = None
        if w_idx is not None and len(vals) > w_idx and vals[w_idx]:
            try:
                wt = float(vals[w_idx])
            except ValueError:
                wt = None
        sec = default_sector
        if s_idx is not None and len(vals) > s_idx and vals[s_idx] not in ("", "-", "Unassigned"):
            sec = vals[s_idx]

        entries.append(
            UniverseEntry(
                ticker=sym,
                name=name,
                sector=sec,
                industry=default_industry,
                is_clinical_stage=(pack_code == "healthcare_biotech_200" and default_industry == "Biotechnology"),
                pack_code=pack_code,
                weight_pct=wt,
            )
        )
    return entries


def fetch_public_big_three() -> list[UniverseEntry]:
    """Fetches FREE live S&P 500, NASDAQ-100, Dow 30, and Healthcare/Biotech 200 (~700+ symbols).

    Sources (verified daily-updated public institutional feeds):
      - S&P 500: Wikipedia GICS table + State Street SPDR SPY daily holdings
      - Dow 30: State Street SPDR DIA daily holdings
      - NASDAQ-100: StockAnalysis live NASDAQ-100 table
      - Healthcare & Biotech 200: State Street SPDR XBI (Biotech) + XLV (Healthcare) daily holdings
    """
    wiki_hdrs = {"User-Agent": "BudFoxCapital/0.1 (research@budfoxcapital.local)"}
    entries: list[UniverseEntry] = []

    with httpx.Client(headers=wiki_hdrs, timeout=30.0, follow_redirects=True) as client:
        # 1. S&P 500 from Wikipedia (rich GICS sector + sub-industry)
        resp = client.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies")
        if resp.status_code == 200:
            for r in _extract_wiki_table(resp.text, {"symbol"}):
                sym = (r.get("symbol") or "").strip().upper()
                if not sym or not re.fullmatch(r"[A-Z]{1,5}([.-][A-Z])?", sym):
                    continue
                entries.append(
                    UniverseEntry(
                        ticker=sym,
                        name=(r.get("security") or sym).strip(),
                        sector=(r.get("gics sector") or "Unknown").strip(),
                        industry=(r.get("gics sub-industry") or "Unknown").strip(),
                        pack_code="sp500",
                    )
                )

        # 2. Official daily State Street SPDR ETF holdings: SPY (weights), DIA (Dow 30), XBI & XLV (Biotech/HC)
        ssga_feeds = [
            ("spy", "sp500", "Unknown", "Unknown"),
            ("dia", "dow30", "Unknown", "Unknown"),
            ("xbi", "healthcare_biotech_200", "Healthcare", "Biotechnology"),
            ("xlv", "healthcare_biotech_200", "Healthcare", "Healthcare"),
        ]
        for etf, pack_code, def_sec, def_ind in ssga_feeds:
            url = f"https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/etfs/us/holdings-daily-us-en-{etf}.xlsx"
            r = client.get(url)
            if r.status_code == 200:
                entries.extend(_parse_ssga_xlsx(r.content, pack_code, def_sec, def_ind))

        # 3. NASDAQ-100 from StockAnalysis public table
        sa = client.get("https://stockanalysis.com/list/nasdaq-100-stocks/")
        if sa.status_code == 200:
            for r in _extract_wiki_table(sa.text, {"symbol"}):
                sym = (r.get("symbol") or "").strip().upper()
                if not sym or not re.fullmatch(r"[A-Z]{1,5}([.-][A-Z])?", sym):
                    continue
                entries.append(
                    UniverseEntry(
                        ticker=sym,
                        name=(r.get("company name") or r.get("company") or sym).strip(),
                        sector="Unknown",
                        industry="Unknown",
                        pack_code="nasdaq100",
                    )
                )

    return entries
