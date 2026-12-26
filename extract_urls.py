from openpyxl import load_workbook

excel_path = "metadata/Wasteer_Data_Collection.xlsx"

workbook = load_workbook(excel_path)

print("Excel loaded successfully!")
print("Available sheets:")

for sheet in workbook.sheetnames:
    print(sheet)
