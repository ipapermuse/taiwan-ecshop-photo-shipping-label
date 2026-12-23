# Taiwan ECShop Photo-to-Shipping Label Automation
# 台灣 ECShop 拍照出貨標籤自動化

By iPaper® / iPapershop, Taichung, Taiwan — https://ipapershop.com.tw
台中逢甲 iPaper® 獨立書店。

![workflow](workflow.png)

TL;DR: Owner photographs a packing slip. AI reads the order, gets the carrier code in ECShop, vector-crops the waybill PDF, and prints it 1:1 on a Brother QL-700. No rasterizing, no compression, no scaling.
店主拍出貨單，AI 查訂單、取寄貨編號、PDF 向量裁切、QL-700 原尺寸列印。不轉圖、不壓縮、不縮放。

## Verified settings / 實測參數
- Brother QL-700, 62mm roll, 300x600 dpi, per-user DEVMODE quality-first
- Y compensation 2.0 so QR stays square; noscale 1:1; SumatraPDF vector print
- FamilyMart / 7-ELEVEN / HiLife waybills: vector crop only
- Preview first, print one, owner confirms, then print the rest
- Final print choice stays with the owner: order + contents + "can print" button

## Workflow / 流程
1. Photo of packing slip with order number.
2. Same browser tab opens ECShop order, checks items, carrier, payment.
3. Download waybill PDF, vector-crop label frame.
4. Print agent on the shop PC (token auth, private network only).
5. Owner confirms shipment receipt; notify customer without links, surname + 您好.

## Rules learned the hard way / 踩坑定版
- Rasterizing or compressing barcodes makes QR codes unscannable. Vector only.
- 300x300 instead of 300x600 degrades barcodes. Lock 300x600 + 62mm.
- Unpaid pending orders: batch-cancel with select-all, reason "訂單逾期未付款".
- Oversold allocation: paid orders first; unpaid packed parcels may be reallocated.
- Print one sample first. Label paper is expensive.

## Privacy / 隱私
No customer names, order numbers, tokens, or addresses in this repo. Keep print-agent tokens and customer data out of git.

Topics: taiwan, ecshop, ecpay, shipping-label, brother-ql700, vector-pdf, barcode, qrcode, automation, bookstore

## Estimated time saved / 預計節省時間
Estimate, not measured guarantee: manual lookup + waybill + print about 5-10 min/order; photo workflow about 1-2 min/order plus owner final confirm. Saving about 4-8 min/order. For 83 orders shipped in one batch, about 5.5-11 hours saved.
預估非保證：手工作業查單、取號、印標約每筆5-10分鐘；拍照流程約每筆1-2分鐘加店主最後確認。每筆省約4-8分鐘；一批83筆約省5.5-11小時。
